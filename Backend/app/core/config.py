import os
from pathlib import Path
from dotenv import load_dotenv

# Try loading from CWD, then fallback to Backend/.env if DATABASE_URL is not set
load_dotenv()
if not os.getenv("DATABASE_URL"):
    backend_env = Path(__file__).resolve().parent.parent.parent / ".env"
    if backend_env.exists():
        load_dotenv(dotenv_path=backend_env)

DATABASE_URL = os.getenv("DATABASE_URL")

class Settings:
    SUPABASE_URL = os.getenv("SUPABASE_URL")
    SUPABASE_KEY = os.getenv("SUPABASE_KEY")
    DATA_ENCRYPTION_KEY = os.getenv("DATA_ENCRYPTION_KEY")
    DEFAULT_ROUTE_MATCH_THRESHOLD = 50.0
    RIDE_EDIT_CUTOFF_MINUTES = 10

settings = Settings()