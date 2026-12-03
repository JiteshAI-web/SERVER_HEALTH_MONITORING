# Datacenter fleet dashboard

The dashboard reads existing rule-based observations from PostgreSQL. It refreshes every five seconds and lists server identity, agent availability, rule health, CPU, RAM usage, network status, graphics visibility, and recent incidents. The agent and external observer remain responsible for Telegram alerts. The dashboard shows the same events after PostgreSQL receives them.

Admin users can rename a server in the dashboard. The name is stored as a display alias keyed by the agent's persistent server ID. Agent logs and Telegram messages retain the configured `SERVER_NAME`. The executive viewer account can view all servers and has no rename permission.

## 1. Prepare the database VM

On the existing PostgreSQL VM, have the database owner apply `database/schema.sql` and `database/dashboard.sql` to your monitoring database. Use the normal private PostgreSQL hostname and verified TLS for inter-VM connections. Allow trusted VM addresses in the firewall and PostgreSQL client authentication configuration. Keep the database private.

Use separate database logins for agent writers and the dashboard. The following grants assume the roles already exist and that you are connected to the monitoring database:

```sql
GRANT USAGE ON SCHEMA public TO fleet_writer, fleet_dashboard;
GRANT INSERT, SELECT ON public.agent_health_events TO fleet_writer;
GRANT SELECT ON public.agent_health_events TO fleet_dashboard;
GRANT SELECT, INSERT, UPDATE ON public.agent_server_aliases TO fleet_dashboard;
```

The agent writer also needs `TEMPORARY` on the monitoring database for batched inserts. Add this privilege on the actual database if it is not already granted. Set `DB_AUTO_CREATE=false` in the agent environments after the owner has set up the schema.

## 2. Install the same agent on each monitored VM

On each Ubuntu VM, copy the project source, install `python3-venv` and `postgresql-client`, then run `sudo ./scripts/install.sh`. Use `sudo ./scripts/update.sh` on existing installations. Edit `/etc/cpu-health-agent/agent.env`:

```dotenv
SERVER_NAME=Database VM
SERVER_GROUP=Production
SERVER_ID=
COMPONENTS_ENABLED=true
NETWORK_ENABLED=true
DB_ENABLED=true
DB_AUTO_CREATE=false
DB_SSLMODE=verify-full
```

Set the existing `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, and verified TLS settings for the writer account. Use `DB_SSLROOTCERT` if needed. Set the Telegram credentials privately and enable Telegram when you are ready for alerts. Leave `SERVER_ID` blank to generate an ID or set a distinct permanent ID on each VM. Avoid copying another VM's ID or state directory. Configure the VM's own network inventory in `/etc/cpu-health-agent/network.yaml`, then restart `cpu-health-agent`. The database VM and the dashboard VM can run the same monitoring agent to report their own health.

Immediately after writing the environment, you can check the connection without writing metrics:

```bash
sudo -u cpu-health-agent /opt/cpu-health-agent/current/.venv/bin/python \
  /opt/cpu-health-agent/current/main.py --check-database --no-telegram \
  --env-file /etc/cpu-health-agent/agent.env \
  --settings /etc/cpu-health-agent/settings.yaml
```

On a VM that can access local drive SMART data, use the [separate storage service](STORAGE_MONITORING.md) where raw disk access requires elevation.

## 3. Install the dashboard on the deployment VM

On the deployment VM, use the same source tree. Install the agent if this VM is monitored. Otherwise run `sudo ./scripts/install.sh --observer-only` to stage the code and services without starting the CPU agent. Install `postgresql-client`. Create a separate dashboard environment readable by the service account:

```bash
sudo install -m 0640 -o root -g cpu-health-agent /dev/null /etc/cpu-health-agent/dashboard.env
sudoedit /etc/cpu-health-agent/dashboard.env
```

Only create the file with `install` when it does not already exist. Set the database settings for the dashboard login and two different strong passwords using `DASHBOARD_ADMIN_PASSWORD` and `DASHBOARD_VIEWER_PASSWORD`. The dashboard account names are `admin` and `viewer`.

```bash
cd /opt/cpu-health-agent/current
sudo -u cpu-health-agent .venv/bin/python -m dashboard --check-db \
  --env-file /etc/cpu-health-agent/dashboard.env --settings /etc/cpu-health-agent/settings.yaml
sudo systemctl enable --now cpu-health-dashboard
sudo journalctl -u cpu-health-dashboard -n 30
```

The dashboard listens only on loopback port 8080. For your own pilot from a workstation, use `ssh -N -L 8080:127.0.0.1:8080 USER@DEPLOYMENT_VM`, then open `http://127.0.0.1:8080`. For the CEO and other users, put an existing private HTTPS reverse proxy in front of the local service, forward the Authorization header, and restrict access to trusted network or VPN clients. Use the viewer account for read-only access. Do not publish the raw HTTP service.

For local development, set both dashboard passwords in a private environment and run `python3 -m dashboard`. Use `python3 -m dashboard --init-db` with schema-owner credentials only if you need to create the dashboard schema and already have the event table. Normal dashboard startup uses the restricted account.

## 4. Connect the external observer

Use one observer on a separate machine with independent egress if possible. For each target in `/etc/cpu-health-agent/availability.yaml`, configure the intended private address, service port, and the exact `target_server_id` shown in that VM's startup report. Keep the observer's PostgreSQL writer and Telegram settings enabled. With that explicit ID, an observer event joins to the same dashboard row even after the VM is renamed. An endpoint must be reachable from the observer in normal operation.

A recent agent sample establishes **Online**. No sample within 45 seconds by default is **Stale**. A fresh, debounced observer failure marks the VM endpoint **Unreachable**. A stale observer does not prove an outage. Reachability checks cannot distinguish a powered-off VM from a stopped service or a blocked path. If a VM was discovered by the observer but has not sent CPU data, it shows **Awaiting agent** unless the observer has confirmed a failure. Choose `--stale-seconds` to match longer collection intervals.

**Graphics** shows **Yes** when a GPU resource is observed, **No** when the collector reports that the VM exposes none, and **Unknown** when there is insufficient data. The network and health columns use the recorded YAML decisions. An incident listing shows what was observed and when. If data cannot reach PostgreSQL or Telegram during an outage, the external observer provides the independent alert path. Existing Internet alerts retain their local retry outbox.

## Roll out shared database settings from an existing .env

After installing or updating the release on each VM, run the rollout script from the workstation that holds the project's private `.env`. It requires verified SSH host keys, SSH key login, and existing non-interactive sudo permission for the installed rollout helper. It copies only database settings. The destination must already have its environment file.

```bash
python3 scripts/rollout-db.py admin@vm-01 admin@vm-02
python3 scripts/rollout-db.py --dashboard admin@dashboard-vm
```

Add `--restart` to reload settings in services already running. Services with Telegram enabled may emit their regular startup report. The dashboard flag selects `dashboard.env` and preserves its local dashboard passwords. When a shared database login is used for the dashboard as well as agents, that role needs both the event-writer and dashboard table permissions. Deploy one VM first and check its database connection before expanding the rollout.

## Enable one VM from its tested local configuration

Stop the foreground monitor first. After the VM has passed its local pilot and the PostgreSQL owner has created the event table, run this on the VM:

```bash
sudo ./scripts/enable-vm-monitoring.sh
journalctl -u cpu-health-agent -f
```

The script stages the release, imports recognized settings from the local `.env`, and preserves the installed server ID or the existing foreground ID. It requires database and Telegram settings, enables CPU, component and network monitoring, checks database writer privileges without inserting data, validates the rules, and starts the service at boot. Its database migration setting is off. Host-specific network settings reside in `/etc/cpu-health-agent/network.yaml` after installation. Configure the external observer separately for VM outages. SMART monitoring remains in the separate storage service where drive access is available.

### Interpret GPU and SMPS status

Select **Readings** beside a server to see the last stored value, timestamp, and availability reason by component. A GPU can be detected while its driver exposes no temperature, utilization, or VRAM readings. Missing optional GPU or SMPS telemetry is shown in its own column. Overall health reflects the monitored rules. A warning or critical rule for GPU or SMPS still takes precedence. SMPS shows **OK** for a healthy sensor result, or **Power available** inferred from a fresh server heartbeat when the sensor is unavailable. The inferred status does not establish physical supply health or redundancy. Readings outside the freshness window are labeled **STALE**.

A dashboard hosted on another VM reads the same actual observations as long as it can connect to the shared PostgreSQL database and the agents are still writing. Publish through the private HTTPS proxy described above. A static-only web host cannot run the Python dashboard or read the database on its own.

### Filesystem usage

**Storage used** shows the highest percentage among the VM's mounted local block filesystems. **Readings** lists each mount, device, filesystem type, used and available capacity, and sample time. The agent measures capacity without using SMART or sudo. SSD/HDD is based on the backing device's Linux rotational flag, which can be virtualized. SMART health remains a separate physical-drive signal. Update the dashboard and each VM's agent to receive this field. Older agents show **Unavailable** until they send the new readings.

Filesystem capacity also has its own [YAML rules](../config/filesystem_rules.yaml). A mounted filesystem at 85% or more for 120 seconds triggers **WARNING**. At 95% or more for 60 seconds it triggers **CRITICAL**. The warning clears below 82%, the critical condition clears below 92%, and a recovery notification requires 120 seconds of stable valid readings after all active conditions clear. Capacity is sampled about every 30 seconds. Bind mounts with the same backing source and capacity share one alert. Set thresholds per deployment in `/etc/cpu-health-agent/filesystem_rules.yaml` on installed VMs. Filesystem incidents use the existing Telegram and PostgreSQL paths.
