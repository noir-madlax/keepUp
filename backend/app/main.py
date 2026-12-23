from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routers.parse import router as parse_router
from app.routers.fetch import router as fetch_router
from app.routers.workflow import router as workflow_router
from app.config import settings
from app.routers import chat
from app.routers import article_views
from app.routers import proxy
from app.routers import x_crawler
from app.routers import public_articles
from app.services.scheduler import SchedulerService
from app.utils.api_auth import ApiAuthMiddleware

app = FastAPI(title="Keep Up API")

# 创建调度器实例
scheduler = SchedulerService()

@app.on_event("startup")
async def startup_event():
    """应用启动时启动调度器"""
    scheduler.start()

@app.on_event("shutdown")
async def shutdown_event():
    """应用关闭时关闭调度器"""
    scheduler.shutdown()

# 访问控制。后添加的中间件在外层，因此 CORS 要放在它后面，401 响应才带跨域头
app.add_middleware(ApiAuthMiddleware)

# CORS 配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册路由
app.include_router(parse_router)
app.include_router(fetch_router)
app.include_router(workflow_router)
app.include_router(chat.router)
app.include_router(article_views.router)
app.include_router(proxy.router)
app.include_router(x_crawler.router)
app.include_router(public_articles.router)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000) 