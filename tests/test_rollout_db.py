from pathlib import Path
import runpy

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
functions = runpy.run_path(str(ROOT / "scripts/rollout-db.py"))


def test_database_rollout_preserves_vm_identity_and_secret_characters(tmp_path):
    destination = tmp_path / "agent.env"
    destination.write_text("SERVER_NAME=VM-A\nSERVER_ID=id-one\nTELEGRAM_ENABLED=true\nDB_USER=old\n")
    source = {"DB_HOST": "internal-db", "DB_USER": "monitor", "DB_NAME": "health",
              "DB_PASSWORD": "look'right\\now# !", "DB_PORT": "5432"}
    functions["replace_settings"](destination, functions["validate"](source))
    result = dotenv_values(destination)
    assert result["SERVER_NAME"] == "VM-A" and result["SERVER_ID"] == "id-one"
    assert result["TELEGRAM_ENABLED"] == "true"
    assert {key: result[key] for key in source} == source
    assert result["DB_ENABLED"] == "true"
    assert destination.read_text().count("DB_USER=") == 1
