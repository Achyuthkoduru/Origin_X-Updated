import os

env_content = f"""GEMINI_API_KEY={os.getenv("GEMINI_API_KEY", "")}
FRONTEND_ORIGIN={os.getenv("FRONTEND_ORIGIN", "https://csm-kings.netlify.app")}

MYSQL_USER={os.getenv("MYSQL_USER", "")}
MYSQL_PASSWORD={os.getenv("MYSQL_PASSWORD", "")}
MYSQL_HOST={os.getenv("MYSQL_HOST", "")}
MYSQL_PORT={os.getenv("MYSQL_PORT", "3306")}
MYSQL_DB={os.getenv("MYSQL_DB", "OriginX_db")}
ENABLE_LOCAL_TORCH={os.getenv("ENABLE_LOCAL_TORCH", "0")}
"""

with open(".env", "w", encoding="utf-8") as f:
    f.write(env_content)

print(".env generated.")
