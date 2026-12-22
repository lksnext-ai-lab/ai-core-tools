"""Delete the "Tenuo Lab" App through the backend's own cascade. Runs INSIDE the backend container (see lab.sh).
Usage: python - [app id] [--delete]. Without --delete it only lists what would go. "LAB: " lines are for the user."""
import os
import sys

from db.database import SessionLocal
import models  # noqa: F401 - registers every mapper
from models.agent import Agent
from models.api_key import APIKey
from models.app import App
from models.middleware import Middleware
from models.silo import Silo
from services.app_service import AppService

APP = "Tenuo Lab"
if os.environ.get("AICT_LOGIN") != "LOCAL":
    sys.exit("Refusing to run: AICT_LOGIN is not LOCAL (this lab is for local development only)")

db = SessionLocal()
query = db.query(App).filter_by(name=APP)  # the name must match even when the id is known
ids = [a for a in sys.argv[1:] if a.isdigit()]
if ids:
    query = query.filter_by(app_id=int(ids[0]))
apps = query.all()
if len(apps) > 1:
    sys.exit(f"Several Apps are named {APP!r}; delete the right one from the UI")
if not apps:
    print(f"LAB: No App named {APP!r} to delete")
    sys.exit()
app_id = apps[0].app_id

if "--delete" not in sys.argv:
    print(f"LAB: App {APP!r} (id {app_id}) and everything in it, including your changes and its metrics:")
    for label, model in (("agents", Agent), ("middlewares", Middleware), ("silos", Silo), ("API keys", APIKey)):
        names = [row.name for row in db.query(model).filter_by(app_id=app_id)]
        print(f"LAB:   {label}: {', '.join(map(str, names)) or 'none'}")
    sys.exit()

if not AppService(db).delete_app(app_id):
    sys.exit(f"Could not delete App {app_id}")
print(f"LAB: Deleted App {APP!r} (id {app_id})")
