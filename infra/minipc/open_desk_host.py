"""Open the registered Long Citilap GUI using the same guarded launcher as Bridge."""
import argparse

from app.connectors import ctdozlite as desk
from app.core.models import ExternalConnection
from app.db import SessionLocal


def main(check_only: bool) -> None:
    with SessionLocal() as db:
        profile = db.query(ExternalConnection).filter_by(
            connector_type="zalo_ctdozlite", enabled=True, label="Long Citilap"
        ).one()
        port = desk._port(profile)
        desk.ensure_local_port_available(db, port, profile)
        if port != 17890 or not desk._home(port).is_dir():
            raise RuntimeError("Check Long Citilap profile in /connections before starting.")
        binary, local = desk.resolve_desk_binary(desk._home(port))
        if not local:
            raise RuntimeError("Missing local Desk build.")
        print(f"Host profile verified on {port}, binary {binary.name}")
    if not check_only:
        desk.start(port, bridge_url="http://127.0.0.1:8080")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    main(parser.parse_args().check)
