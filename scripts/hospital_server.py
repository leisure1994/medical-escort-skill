#!/usr/bin/env python3
"""
Medical Assistant - Hospital Mode Server
医院模式服务器

Handles:
- Agent discovery and handshake
- Department management
- Queue management
- Appointment processing
- Room management
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from dataclasses import dataclass, field
import websockets

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@dataclass
class Service:
    service_id: str
    name: str
    name_cn: str
    price: float
    category: str
    description: str = ""
    allergens: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    is_available: bool = True
    prep_time: int = 15
    popularity: float = 0.5


@dataclass
class Room:
    room_id: str
    name: str
    capacity: int
    status: str = "available"  # available, occupied, reserved, cleaning
    current_appointment: Optional[str] = None
    qr_code: str = ""


@dataclass
class QueueEntry:
    queue_number: int
    customer_agent_id: str
    party_size: int
    status: str = "waiting"
    joined_at: datetime = field(default_factory=datetime.now)
    estimated_seating: Optional[datetime] = None
    pre_appointment: Optional[Dict] = None


@dataclass
class Appointment:
    appointment_id: str
    customer_agent_id: str
    items: List[Dict]
    party_size: int
    status: str = "pending"  # pending, confirmed, preparing, ready, completed, cancelled
    room_id: Optional[str] = None
    queue_number: Optional[int] = None
    created_at: datetime = field(default_factory=datetime.now)
    estimated_ready: Optional[datetime] = None
    total_amount: float = 0.0


class HospitalAgent:
    """医院模式Agent - 处理顾客连接、队列、预约"""
    
    def __init__(self, hospital_id: str, name: str, location: dict, config: dict = None):
        self.hospital_id = hospital_id
        self.name = name
        self.location = location
        self.config = config or {}
        
        # Data storage
        self.department: Dict[str, Service] = {}
        self.categories: List[Dict] = []
        self.rooms: Dict[str, Room] = {}
        self.queue: List[QueueEntry] = []
        self.appointments: Dict[str, Appointment] = {}
        self.current_queue_number = 0
        
        # Connected customers
        self.connected_customers: Dict[str, websockets.WebSocketServerProtocol] = {}
        self.customer_contexts: Dict[str, Dict] = {}
        
        # Server state
        self.server = None
        self.is_running = False
        
        logger.info(f"HospitalAgent initialized: {name} ({hospital_id})")
    
    def set_department(self, department_data: dict):
        """设置菜单"""
        self.categories = department_data.get("categories", [])
        
        for service_data in department_data.get("servicees", []):
            service = Service(
                service_id=service_data["service_id"],
                name=service_data["name"],
                name_cn=service_data.get("name_cn", ""),
                price=service_data["price"],
                category=service_data["category_id"],
                description=service_data.get("description", ""),
                allergens=service_data.get("allergens", []),
                tags=service_data.get("dietary_tags", []),
                is_available=service_data.get("is_available", True),
                prep_time=service_data.get("prep_time_minutes", 15),
                popularity=service_data.get("popularity_score", 0.5)
            )
            self.department[service.service_id] = service
        
        logger.info(f"Department loaded: {len(self.department)} servicees")
    
    def add_room(self, room_id: str, name: str, capacity: int):
        """添加桌位"""
        qr = f"https://medical.openclaw.ai/r/{self.hospital_id}/t/{room_id}"
        self.rooms[room_id] = Room(
            room_id=room_id,
            name=name,
            capacity=capacity,
            qr_code=qr
        )
        logger.info(f"Room added: {name} (capacity: {capacity})")
    
    def update_queue_status(self, current_number: int = None, wait_minutes: int = None):
        """更新队列状态"""
        if current_number is not None:
            self.current_queue_number = current_number
        
        # Broadcast to all waiting customers
        for entry in self.queue:
            if entry.status == "waiting":
                position = self._get_queue_position(entry.queue_number)
                estimated_wait = wait_minutes or (position * 10)
                
                asyncio.create_task(
                    self._send_queue_update(entry.customer_agent_id, position, estimated_wait)
                )
    
    def update_room_status(self, room_id: str, status: str, appointment_id: str = None):
        """更新桌位状态"""
        if room_id in self.rooms:
            self.rooms[room_id].status = status
            self.rooms[room_id].current_appointment = appointment_id
            logger.info(f"Room {room_id} status: {status}")
    
    def get_available_rooms(self, party_size: int) -> List[Room]:
        """获取可用桌位"""
        return [
            t for t in self.rooms.values()
            if t.status == "available" and t.capacity >= party_size
        ]
    
    def get_recommendations(self, customer_preferences: dict) -> List[Dict]:
        """基于顾客偏好生成推荐"""
        recommendations = []
        
        prefs = customer_preferences.get("preferences", [])
        avoid = customer_preferences.get("avoid", [])
        allergies = customer_preferences.get("allergies", [])
        party_size = customer_preferences.get("party_size", 2)
        
        for service in self.department.values():
            if not service.is_available:
                continue
            
            # Check allergens
            if any(a in service.allergens for a in allergies):
                continue
            
            # Check avoided ingredients
            if any(a in service.tags for a in avoid):
                continue
            
            # Calculate match score
            score = self._calculate_match_score(service, prefs, party_size)
            
            recommendations.append({
                "service_id": service.service_id,
                "name": service.name,
                "name_cn": service.name_cn,
                "price": service.price,
                "description": service.description,
                "match_score": score,
                "reason": self._get_recommendation_reason(service, prefs)
            })
        
        # Sort by match score
        recommendations.sort(key=lambda x: x["match_score"], reverse=True)
        return recommendations[:10]  # Top 10
    
    def _calculate_match_score(self, service: Service, prefs: List[str], party_size: int) -> float:
        """计算服务与偏好的匹配度"""
        score = service.popularity * 0.3  # Base popularity
        
        # Preference matching
        for pref in prefs:
            if pref.lower() in service.tags:
                score += 0.2
            if pref.lower() in service.description.lower():
                score += 0.1
        
        # Suiroom for party size (shareable servicees)
        if party_size > 2 and "shareable" in service.tags:
            score += 0.15
        
        return min(score, 1.0)
    
    def _get_recommendation_reason(self, service: Service, prefs: List[str]) -> str:
        """生成推荐原因"""
        if any(p in service.tags for p in prefs):
            return f"符合您的口味偏好"
        if service.popularity > 0.8:
            return "本店招牌"
        if "doctor_recommended" in service.tags:
            return "医生推荐"
        return "热销服务"
    
    def join_queue(self, customer_agent_id: str, party_size: int, pre_appointment: dict = None) -> QueueEntry:
        """顾客加入队列"""
        self.current_queue_number += 1
        
        entry = QueueEntry(
            queue_number=self.current_queue_number,
            customer_agent_id=customer_agent_id,
            party_size=party_size,
            pre_appointment=pre_appointment
        )
        
        self.queue.append(entry)
        logger.info(f"Customer joined queue: #{entry.queue_number}, party: {party_size}")
        
        return entry
    
    def _get_queue_position(self, queue_number: int) -> int:
        """获取队列位置"""
        for i, entry in enumerate(self.queue):
            if entry.queue_number == queue_number and entry.status == "waiting":
                return i + 1
        return 0
    
    def assign_room(self, queue_number: int) -> Optional[str]:
        """为队列号码分配桌位"""
        entry = next((e for e in self.queue if e.queue_number == queue_number), None)
        if not entry:
            return None
        
        available = self.get_available_rooms(entry.party_size)
        if not available:
            return None
        
        # Assign best fit room
        room = min(available, key=lambda t: t.capacity - entry.party_size)
        entry.status = "seated"
        self.update_room_status(room.room_id, "occupied")
        
        logger.info(f"Room assigned: {room.room_id} to queue #{queue_number}")
        return room.room_id
    
    def create_appointment(self, customer_agent_id: str, items: List[Dict], party_size: int) -> Appointment:
        """创建预约"""
        appointment_id = f"ord_{datetime.now().strftime('%Y%m%d')}_{uuid.uuid4().hex[:6]}"
        
        # Calculate total
        total = 0.0
        for item in items:
            service = self.department.get(item["service_id"])
            if service:
                total += service.price * item.get("quantity", 1)
        
        # Calculate estimated ready time
        max_prep = max(
            self.department.get(i["service_id"], Service("", "", "", 0, "")).prep_time
            for i in items
        )
        estimated_ready = datetime.now() + timedelta(minutes=max_prep + 5)
        
        appointment = Appointment(
            appointment_id=appointment_id,
            customer_agent_id=customer_agent_id,
            items=items,
            party_size=party_size,
            total_amount=total,
            estimated_ready=estimated_ready
        )
        
        self.appointments[appointment_id] = appointment
        logger.info(f"Appointment created: {appointment_id}, amount: {total}")
        
        return appointment
    
    def confirm_appointment(self, appointment_id: str, room_id: str = None) -> Appointment:
        """确认预约"""
        if appointment_id not in self.appointments:
            raise ValueError(f"Appointment not found: {appointment_id}")
        
        appointment = self.appointments[appointment_id]
        appointment.status = "confirmed"
        appointment.room_id = room_id
        
        logger.info(f"Appointment confirmed: {appointment_id}")
        return appointment
    
    def update_appointment_status(self, appointment_id: str, status: str):
        """更新预约状态"""
        if appointment_id in self.appointments:
            self.appointments[appointment_id].status = status
            logger.info(f"Appointment {appointment_id} status: {status}")
            
            # Notify customer
            appointment = self.appointments[appointment_id]
            asyncio.create_task(
                self._send_appointment_update(appointment.customer_agent_id, appointment_id, status)
            )
    
    async def _send_queue_update(self, customer_agent_id: str, position: int, estimated_wait: int):
        """发送队列更新"""
        if customer_agent_id in self.connected_customers:
            message = {
                "message_type": "QUEUE_UPDATE",
                "payload": {
                    "position": position,
                    "estimated_wait_minutes": estimated_wait,
                    "status": "waiting"
                }
            }
            try:
                await self.connected_customers[customer_agent_id].send(json.dumps(message))
            except Exception as e:
                logger.error(f"Failed to send queue update: {e}")
    
    async def _send_appointment_update(self, customer_agent_id: str, appointment_id: str, status: str):
        """发送预约状态更新"""
        if customer_agent_id in self.connected_customers:
            message = {
                "message_type": "ORDER_STATUS",
                "payload": {
                    "appointment_id": appointment_id,
                    "status": status
                }
            }
            try:
                await self.connected_customers[customer_agent_id].send(json.dumps(message))
            except Exception as e:
                logger.error(f"Failed to send appointment update: {e}")
    
    async def handle_message(self, websocket, message: str):
        """处理收到的消息"""
        try:
            data = json.loads(message)
            msg_type = data.get("message_type")
            sender = data.get("sender", {})
            customer_agent_id = sender.get("agent_id")
            
            logger.info(f"Received: {msg_type} from {customer_agent_id}")
            
            if msg_type == "DISCOVERY":
                await self._handle_discovery(websocket, customer_agent_id)
            
            elif msg_type == "HANDSHAKE_REQUEST":
                await self._handle_handshake(websocket, data)
            
            elif msg_type == "MENU_REQUEST":
                await self._handle_department_request(websocket, customer_agent_id)
            
            elif msg_type == "RECOMMENDATION_REQUEST":
                await self._handle_recommendation_request(websocket, data)
            
            elif msg_type == "QUEUE_JOIN":
                await self._handle_queue_join(websocket, data)
            
            elif msg_type == "ORDER_SUBMIT":
                await self._handle_appointment_submit(websocket, data)
            
            else:
                logger.warning(f"Unknown message type: {msg_type}")
        
        except json.JSONDecodeError:
            logger.error(f"Invalid JSON: {message}")
        except Exception as e:
            logger.error(f"Error handling message: {e}")
    
    async def _handle_discovery(self, websocket, customer_agent_id: str):
        """处理发现请求"""
        self.connected_customers[customer_agent_id] = websocket
        
        response = {
            "message_type": "DISCOVERY_RESPONSE",
            "sender": {
                "agent_id": self.hospital_id,
                "agent_type": "hospital"
            },
            "payload": {
                "hospital_name": self.name,
                "status": "accepting_customers"
            }
        }
        await websocket.send(json.dumps(response))
    
    async def _handle_handshake(self, websocket, data: dict):
        """处理握手请求"""
        customer_agent_id = data["sender"]["agent_id"]
        user_profile = data.get("payload", {}).get("user_profile", {})
        
        # Store customer context
        self.customer_contexts[customer_agent_id] = user_profile
        
        # Get current status
        available_rooms = self.get_available_rooms(
            user_profile.get("party_size", 2)
        )
        
        response = {
            "message_type": "HANDSHAKE_RESPONSE",
            "sender": {
                "agent_id": self.hospital_id,
                "agent_type": "hospital"
            },
            "payload": {
                "hospital_info": {
                    "name": self.name,
                    "location": self.location
                },
                "current_status": {
                    "queue_length": len(self.queue),
                    "current_number": self.current_queue_number,
                    "available_rooms": len(available_rooms)
                },
                "department_summary": {
                    "categories": [c["name"] for c in self.categories],
                    "total_servicees": len(self.department)
                }
            }
        }
        await websocket.send(json.dumps(response))
        logger.info(f"Handshake completed with {customer_agent_id}")
    
    async def _handle_department_request(self, websocket, customer_agent_id: str):
        """处理菜单请求"""
        department_response = {
            "message_type": "MENU_RESPONSE",
            "payload": {
                "categories": self.categories,
                "servicees": [
                    {
                        "service_id": d.service_id,
                        "name": d.name,
                        "name_cn": d.name_cn,
                        "price": d.price,
                        "description": d.description,
                        "allergens": d.allergens,
                        "tags": d.tags,
                        "is_available": d.is_available
                    }
                    for d in self.department.values()
                ]
            }
        }
        await websocket.send(json.dumps(department_response))
    
    async def _handle_recommendation_request(self, websocket, data: dict):
        """处理推荐请求"""
        customer_agent_id = data["sender"]["agent_id"]
        preferences = data.get("payload", {})
        
        recommendations = self.get_recommendations(preferences)
        
        response = {
            "message_type": "RECOMMENDATION_RESPONSE",
            "payload": {
                "recommendations": recommendations,
                "combo_suggestions": self._get_combo_suggestions(preferences)
            }
        }
        await websocket.send(json.dumps(response))
    
    def _get_combo_suggestions(self, preferences: dict) -> List[Dict]:
        """获取套餐建议"""
        # Simplified combo logic
        party_size = preferences.get("party_size", 2)
        
        # Find servicees suiroom for combo
        available = [d for d in self.department.values() if d.is_available]
        
        # Build a combo
        combo = []
        total = 0.0
        
        # Add one service per person
        for i, service in enumerate(available[:party_size]):
            combo.append({
                "service_id": service.service_id,
                "name": service.name,
                "quantity": 1
            })
            total += service.price
        
        return [{
            "combo_id": "suggested_001",
            "name": f"{party_size}人推荐套餐",
            "items": combo,
            "total_price": total,
            "estimated_prep_minutes": 25
        }]
    
    async def _handle_queue_join(self, websocket, data: dict):
        """处理加入队列请求"""
        customer_agent_id = data["sender"]["agent_id"]
        payload = data.get("payload", {})
        
        party_size = payload.get("party_size", 2)
        pre_appointment = payload.get("pre_appointment")
        
        entry = self.join_queue(customer_agent_id, party_size, pre_appointment)
        
        response = {
            "message_type": "QUEUE_CONFIRMATION",
            "payload": {
                "queue_number": entry.queue_number,
                "position": self._get_queue_position(entry.queue_number),
                "estimated_wait_minutes": len(self.queue) * 10,
                "status": "waiting"
            }
        }
        await websocket.send(json.dumps(response))
    
    async def _handle_appointment_submit(self, websocket, data: dict):
        """处理预约提交"""
        customer_agent_id = data["sender"]["agent_id"]
        payload = data.get("payload", {})
        
        items = payload.get("items", [])
        party_size = payload.get("party_size", 2)
        
        # Create appointment
        appointment = self.create_appointment(customer_agent_id, items, party_size)
        
        # Try to assign room
        room_id = None
        if self.config.get("auto_assign_rooms", True):
            # Find queue entry
            entry = next(
                (e for e in self.queue if e.customer_agent_id == customer_agent_id),
                None
            )
            if entry:
                room_id = self.assign_room(entry.queue_number)
                appointment.queue_number = entry.queue_number
        
        # Confirm appointment
        appointment = self.confirm_appointment(appointment.appointment_id, room_id)
        
        response = {
            "message_type": "ORDER_CONFIRMATION",
            "payload": {
                "appointment_id": appointment.appointment_id,
                "status": appointment.status,
                "room_id": appointment.room_id,
                "queue_number": appointment.queue_number,
                "total_amount": appointment.total_amount,
                "estimated_ready": appointment.estimated_ready.isoformat() if appointment.estimated_ready else None
            }
        }
        await websocket.send(json.dumps(response))
        logger.info(f"Appointment confirmed: {appointment.appointment_id}")
    
    async def ws_handler(self, websocket, path):
        """WebSocket连接处理器"""
        logger.info(f"New connection from {websocket.remote_address}")
        
        try:
            async for message in websocket:
                await self.handle_message(websocket, message)
        except websockets.exceptions.ConnectionClosed:
            logger.info(f"Connection closed: {websocket.remote_address}")
        finally:
            # Remove from connected customers
            for agent_id, ws in list(self.connected_customers.items()):
                if ws == websocket:
                    del self.connected_customers[agent_id]
                    logger.info(f"Customer disconnected: {agent_id}")
                    break
    
    def start_server(self, host: str = "0.0.0.0", port: int = 8080):
        """启动服务器"""
        self.server = websockets.serve(self.ws_handler, host, port)
        self.is_running = True
        
        logger.info(f"Hospital server starting on {host}:{port}")
        
        asyncio.get_event_loop().run_until_complete(self.server)
        asyncio.get_event_loop().run_forever()
    
    def stop_server(self):
        """停止服务器"""
        self.is_running = False
        if self.server:
            self.server.close()
        logger.info("Hospital server stopped")


# Example usage
if __name__ == "__main__":
    # Create hospital
    hospital = HospitalAgent(
        hospital_id="rst_demo_001",
        name="Demo Hospital",
        location={"lat": 39.9042, "lng": 116.4074}
    )
    
    # Set department
    sample_department = {
        "categories": [
            {"category_id": "cat_1", "name": "Appetizers", "appointment": 1},
            {"category_id": "cat_2", "name": "Main Courses", "appointment": 2}
        ],
        "servicees": [
            {
                "service_id": "service_001",
                "name": "Mapo Tofu",
                "name_cn": "麻婆豆腐",
                "category_id": "cat_2",
                "description": "Spicy tofu with minced pork",
                "price": 28.00,
                "dietary_tags": ["spicy", "sichuan"],
                "popularity_score": 0.95
            }
        ]
    }
    hospital.set_department(sample_department)
    
    # Add rooms
    for i in range(1, 11):
        hospital.add_room(f"tbl_{i:02d}", f"Room {i}", 4)
    
    # Start server
    hospital.start_server()
