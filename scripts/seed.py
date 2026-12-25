"""Seed the MongoDB demo CRM with invented leads. Usage: python -m scripts.seed [--reset]"""
import argparse

from pymongo import MongoClient

from crm_agent.config import get_settings
from crm_agent.store import CRMStore


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Drop collections before seeding (always reseeds)")
    args = parser.parse_args()
    settings = get_settings()
    client = MongoClient(settings.mongo_url, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    store = CRMStore(client[settings.mongo_db])
    store.reset(seed=True)
    print(f"seeded {len(store.list_leads())} invented leads into {settings.mongo_db}; approvals={len(store.list_approvals())}")
    client.close()


if __name__ == "__main__":
    main()
