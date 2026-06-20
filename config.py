import os
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# On Render, set PERSIST_DIR to the mount path of the attached persistent
# disk (e.g. /var/data) so the SQLite file and uploaded files survive
# deploys/restarts. Locally this just defaults to the project root, so
# nothing changes for local development.
PERSIST_DIR = os.getenv("PERSIST_DIR", BASE_DIR)

class Config:
    SECRET_KEY          = os.getenv("SECRET_KEY", "dev-secret")
    GEMINI_API_KEY   = os.getenv("ANTHROPIC_API_KEY", "")
    # SQLite file lives on the persistent disk in production (see PERSIST_DIR
    # above); falls back to the project root for local dev.
    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL",
        f"sqlite:///{os.path.join(PERSIST_DIR, 'freightflow.db')}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    PLATFORM_FEE_PCT    = float(os.getenv("PLATFORM_FEE_PCT", 26.7))

    # Root directory for user-uploaded files (complaint evidence, compliance
    # documents, invoices). Lives on the persistent disk in production.
    UPLOAD_ROOT = os.path.join(PERSIST_DIR, "uploads")

    # Mail
    MAIL_SERVER         = os.getenv("MAIL_SERVER", "localhost")
    MAIL_PORT           = int(os.getenv("MAIL_PORT", 587))
    MAIL_USE_TLS        = os.getenv("MAIL_USE_TLS", "True") == "True"
    MAIL_USERNAME       = os.getenv("MAIL_USERNAME")
    MAIL_PASSWORD       = os.getenv("MAIL_PASSWORD")
    MAIL_DEFAULT_SENDER = os.getenv("MAIL_USERNAME", "support@movement.com")

    # Celery
    CELERY_BROKER_URL       = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    CELERY_RESULT_BACKEND   = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")

    # AI Matching weights
    AI_PRICE_WEIGHT     = 0.50
    AI_PERF_WEIGHT      = 0.35
    AI_PROX_WEIGHT      = 0.15

class DevelopmentConfig(Config):
    DEBUG = True

class ProductionConfig(Config):
    DEBUG = False

config = {
    "development": DevelopmentConfig,
    "production":  ProductionConfig,
    "default":     DevelopmentConfig,
}
