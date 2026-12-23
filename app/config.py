from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    database_url: str = "mysql+aiomysql://root:root@localhost:3306/tomato_live"
    redis_url: str = "redis://default:oNNBQzTG9V09lcDFbteLua50aaT0as4H@downtown-yoke-neofresh-90183.db.redis.io:11712"
    jwt_secret: str = "super-secret-dev-key"
    jwt_algorithm: str = "HS256"
    webhook_secret: str = "whsec_aiopen_r2_test"
    enable_eval_hooks: bool = True
    gemini_api_key: str = ""

    class Config:
        env_file = ".env"

settings = Settings()