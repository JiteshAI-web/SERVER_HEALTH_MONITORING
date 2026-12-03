from utils.vm_config import resolved_agent_env


def test_setup_preserves_dashboard_identity_and_does_not_copy_dashboard_passwords(tmp_path):
    source = tmp_path / ".env"
    source.write_text("SERVER_NAME=bfl-server3\nSERVER_ID=\nDASHBOARD_ADMIN_PASSWORD=test\n")
    deployed = tmp_path / "agent.env"
    deployed.write_text("SERVER_ID=\n")
    local_id = tmp_path / "local-id"
    local_id.write_text("existing-vm-id\n")
    service_id = tmp_path / "service-id"
    values = resolved_agent_env(source, deployed, local_id, service_id)
    assert values["SERVER_ID"] == "existing-vm-id"
    assert values["SERVER_NAME"] == "bfl-server3"
    assert "DASHBOARD_ADMIN_PASSWORD" not in values
    assert values["NETWORK_ENABLED"] == "true"
    assert values["DB_AUTO_CREATE"] == "false"
    disabled = resolved_agent_env(source, deployed, local_id, service_id, telegram=False)
    assert disabled["TELEGRAM_ENABLED"] == "false"
    service_id.write_text("deployed-id\n")
    assert resolved_agent_env(source, deployed, local_id, service_id)["SERVER_ID"] == "deployed-id"
