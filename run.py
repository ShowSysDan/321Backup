import os

from dotenv import load_dotenv

load_dotenv()

from app import create_app  # noqa: E402

app = create_app(os.environ.get("FLASK_ENV", "default"))

if __name__ == "__main__":
    # Development server only (production runs gunicorn from the systemd unit).
    # Listens on localhost unless FLASK_HOST says otherwise; the debugger is on only
    # with FLASK_DEBUG=1 (config.DevelopmentConfig).
    app.run(
        host=os.environ.get("FLASK_HOST", "127.0.0.1"),
        port=int(os.environ.get("FLASK_PORT", 5321)),
        use_reloader=False,
    )
