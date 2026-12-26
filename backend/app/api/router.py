from fastapi import APIRouter

from app.api.routes.auth import router as auth_router
from app.api.routes.cart import router as cart_router
from app.api.routes.chat import router as chat_router
from app.api.routes.eval import router as eval_router
from app.api.routes.health import router as health_router
from app.api.routes.menus import router as menus_router
from app.api.routes.orders import router as orders_router
from app.api.routes.profile import router as profile_router
from app.api.routes.restaurants import router as restaurants_router

api_router = APIRouter(prefix="/api")
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(profile_router)
api_router.include_router(restaurants_router)
api_router.include_router(menus_router)
api_router.include_router(cart_router)
api_router.include_router(orders_router)
api_router.include_router(chat_router)
api_router.include_router(eval_router)
