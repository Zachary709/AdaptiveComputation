import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from adaptive_service.api.events import router
from adaptive_service.store.db import Database


database = Database(Path(sys.argv[1]) / "service.db")
database.init_schema()
app = FastAPI()
app.state.db = database
app.include_router(router, prefix="/api/v1")


@app.get("/healthz")
def health():
    snapshot = database.latest_snapshot()
    return {"snapshot_id": snapshot["snapshot_id"] if snapshot else None}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]))
