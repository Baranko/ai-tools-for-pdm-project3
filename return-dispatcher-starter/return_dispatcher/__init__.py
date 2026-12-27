"""Application factory for the local return dispatcher."""

import os
from pathlib import Path

from flask import Flask
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_app(test_config=None):
    if not (test_config or {}).get("TESTING"):
        load_dotenv(PROJECT_ROOT / ".env", override=False)
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=os.environ.get(
            "RETURN_DISPATCHER_DATABASE",
            str(PROJECT_ROOT / "data" / "runtime" / "return_dispatcher.sqlite3"),
        ),
        SEED_DIRECTORY=PROJECT_ROOT / "data",
        AGENT_SPEC_PATH=PROJECT_ROOT / "agent-spec.md",
        POLICY_DIRECTORY=PROJECT_ROOT / "policy",
        YANDEX_API_KEY=os.environ.get("YANDEX_API_KEY", ""),
        YANDEX_FOLDER_ID=os.environ.get("YANDEX_FOLDER_ID", ""),
        YANDEX_MODEL_URI=os.environ.get("YANDEX_MODEL_URI", ""),
        YANDEX_BASE_URL=os.environ.get("YANDEX_BASE_URL", "https://ai.api.cloud.yandex.net/v1"),
        YANDEX_TEMPERATURE=os.environ.get("YANDEX_TEMPERATURE", "0.3"),
        YANDEX_MAX_TOKENS=os.environ.get("YANDEX_MAX_TOKENS", "4000"),
        YANDEX_TIMEOUT=os.environ.get("YANDEX_TIMEOUT", "60"),
    )
    if test_config is not None:
        app.config.update(test_config)
    database = Path(app.config["DATABASE"])
    if not database.is_absolute():
        database = PROJECT_ROOT / database
    app.config["DATABASE"] = database

    from . import db, views

    db.init_app(app)
    app.register_blueprint(views.bp)
    return app
