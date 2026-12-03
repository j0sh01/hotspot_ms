import frappe
from frappe.utils import add_days, flt, get_datetime, getdate, now_datetime, time_diff_in_seconds


def _payment_total(since: str) -> float:
    row = frappe.db.sql(
        """
        select coalesce(sum(amount), 0)
        from `tabPayment Transaction`
        where status = 'Successful'
          and coalesce(completed_on, creation) >= %s
        """,
        (since,),
    )
    return flt(row[0][0] if row else 0)


@frappe.whitelist()
def get_dashboard_data():
    """Everything the network desk needs, in one request."""
    now = now_datetime()
    today = getdate(now)
    today_start = f"{today} 00:00:00"
    week_start = f"{add_days(today, -6)} 00:00:00"

    routers = frappe.get_all(
        "Nas Device",
        filters={"enabled": 1},
        fields=[
            "name",
            "device_name",
            "vpn_ip_address",
            "status",
            "last_heartbeat",
            "location",
            "agent_version",
            "last_provisioned_on",
        ],
        order_by="device_name asc",
    )
    aps = frappe.get_all(
        "Access Point",
        fields=["name", "ap_name", "lan_ip", "status", "last_ping", "nas_device"],
        order_by="ap_name asc",
    )
    active_clients = frappe.get_all(
        "Hotspot Active Client",
        fields=[
            "name",
            "mac_address",
            "ip_address",
            "nas_device",
            "download_bytes",
            "upload_bytes",
            "connected_since",
        ],
        order_by="connected_since desc",
    )

    open_sessions = frappe.get_all(
        "Hotspot Session",
        filters={"session_status": "Open"},
        fields=[
            "name",
            "session_id",
            "voucher",
            "mac_address",
            "nas_device",
            "start_time",
            "total_mb",
            "gate_state",
        ],
        order_by="start_time desc",
        ignore_permissions=True,
    )
    sessions_by_mac = {}
    for session in open_sessions:
        sessions_by_mac.setdefault(session.mac_address, session)

    voucher_names = [s.voucher for s in open_sessions if s.voucher]
    vouchers = frappe.get_all(
        "Hotspot Voucher",
        filters={"status": "Active"},
        fields=["name", "voucher_code", "device_mac", "plan", "status"],
        ignore_permissions=True,
    )
    if voucher_names:
        vouchers.extend(
            frappe.get_all(
                "Hotspot Voucher",
                filters={"name": ("in", voucher_names)},
                fields=["name", "voucher_code", "device_mac", "plan", "status"],
                ignore_permissions=True,
            )
        )
    vouchers_by_mac = {v.device_mac: v for v in vouchers if v.device_mac}
    vouchers_by_name = {v.name: v for v in vouchers}
    plan_names = {
        p.name: p.plan_name
        for p in frappe.get_all("Hotspot Plan", fields=["name", "plan_name"])
    }

    clients_by_router = {}
    for client in active_clients:
        clients_by_router[client.nas_device] = clients_by_router.get(client.nas_device, 0) + 1
        session = sessions_by_mac.get(client.mac_address)
        voucher = vouchers_by_mac.get(client.mac_address)
        if not voucher and session and session.voucher:
            voucher = vouchers_by_name.get(session.voucher)

        client.session_id = session.session_id if session else None
        client.gate_state = session.gate_state if session else None
        client.voucher_code = voucher.voucher_code if voucher else None
        client.voucher_status = voucher.status if voucher else "Null"
        client.plan = voucher.plan if voucher else None
        client.plan_name = plan_names.get(voucher.plan) if voucher else None

    aps_by_router = {}
    for ap in aps:
        aps_by_router.setdefault(ap.nas_device, []).append(ap)
    for router in routers:
        router_aps = aps_by_router.get(router.name, [])
        router.aps_total = len(router_aps)
        router.aps_online = sum(1 for ap in router_aps if ap.status == "Online")
        router.clients_online = clients_by_router.get(router.name, 0)
        router.heartbeat_age_seconds = (
            time_diff_in_seconds(now, router.last_heartbeat)
            if router.last_heartbeat
            else None
        )

    sessions_today = frappe.db.count(
        "Hotspot Session", {"start_time": (">=", today_start)}
    )
    revenue_today = _payment_total(today_start)
    revenue_week = _payment_total(week_start)
    data_row = frappe.db.sql(
        """
        select coalesce(sum(total_mb), 0)
        from `tabHotspot Session`
        where start_time >= %s
        """,
        (today_start,),
    )
    data_today_gb = round(flt(data_row[0][0]) / 1024, 2)

    session_rows = frappe.db.sql(
        """
        select date(start_time) as day,
               count(*) as sessions,
               coalesce(sum(total_mb), 0) as data_mb
        from `tabHotspot Session`
        where start_time >= %s
        group by date(start_time)
        """,
        (week_start,),
        as_dict=True,
    )
    revenue_rows = frappe.db.sql(
        """
        select date(coalesce(completed_on, creation)) as day,
               coalesce(sum(amount), 0) as revenue
        from `tabPayment Transaction`
        where status = 'Successful'
          and coalesce(completed_on, creation) >= %s
        group by date(coalesce(completed_on, creation))
        """,
        (week_start,),
        as_dict=True,
    )
    session_by_day = {str(row.day): row for row in session_rows}
    revenue_by_day = {str(row.day): row for row in revenue_rows}

    trend = []
    for offset in range(7):
        day = add_days(today, offset - 6)
        key = str(day)
        session_row = session_by_day.get(key)
        revenue_row = revenue_by_day.get(key)
        trend.append(
            {
                "date": key,
                "label": day.strftime("%a"),
                "sessions": session_row.sessions if session_row else 0,
                "data_gb": round(flt(session_row.data_mb) / 1024, 2) if session_row else 0,
                "revenue": flt(revenue_row.revenue) if revenue_row else 0,
            }
        )

    plan_mix = frappe.db.sql(
        """
        select v.plan,
               coalesce(p.plan_name, v.plan) as plan_name,
               count(*) as count
        from `tabHotspot Voucher` v
        left join `tabHotspot Plan` p on p.name = v.plan
        where v.status = 'Active'
        group by v.plan, p.plan_name
        order by count desc
        limit 6
        """,
        as_dict=True,
    )

    recent_sessions = frappe.get_all(
        "Hotspot Session",
        fields=[
            "session_id",
            "voucher",
            "mac_address",
            "nas_device",
            "start_time",
            "stop_time",
            "total_mb",
            "session_status",
            "gate_state",
        ],
        order_by="start_time desc",
        limit=8,
        ignore_permissions=True,
    )
    recent_vouchers = frappe.get_all(
        "Hotspot Voucher",
        filters={"name": ("in", [s.voucher for s in recent_sessions if s.voucher])},
        fields=["name", "voucher_code", "plan"],
        ignore_permissions=True,
    ) if any(s.voucher for s in recent_sessions) else []
    recent_voucher_map = {v.name: v for v in recent_vouchers}
    for session in recent_sessions:
        voucher = recent_voucher_map.get(session.voucher)
        session.voucher_code = voucher.voucher_code if voucher else None
        session.plan_name = plan_names.get(voucher.plan) if voucher else None

    offline_routers = [r for r in routers if (r.status or "") != "Online"]
    offline_aps = [ap for ap in aps if (ap.status or "") != "Online"]
    ghost_clients = [c for c in active_clients if not c.voucher_code]
    stale_routers = [
        r
        for r in routers
        if (r.status or "") == "Online"
        and r.heartbeat_age_seconds is not None
        and r.heartbeat_age_seconds > 300
    ]
    pending_gates = sum(
        1 for s in open_sessions if (s.gate_state or "") in {"Mid Pending", "End Pending"}
    )

    alerts = []
    if offline_routers:
        alerts.append(
            {
                "severity": "red",
                "title": f"{len(offline_routers)} router(s) offline",
                "detail": ", ".join(r.device_name or r.name for r in offline_routers[:4]),
            }
        )
    if stale_routers:
        alerts.append(
            {
                "severity": "amber",
                "title": f"{len(stale_routers)} router(s) with a stale heartbeat",
                "detail": "No heartbeat for over 5 minutes: "
                + ", ".join(r.device_name or r.name for r in stale_routers[:4]),
            }
        )
    if offline_aps:
        alerts.append(
            {
                "severity": "amber",
                "title": f"{len(offline_aps)} access point(s) offline",
                "detail": ", ".join(ap.ap_name or ap.name for ap in offline_aps[:4]),
            }
        )
    if ghost_clients:
        alerts.append(
            {
                "severity": "amber",
                "title": f"{len(ghost_clients)} active client(s) without a voucher",
                "detail": "These devices are online but have no active voucher attached.",
            }
        )
    if pending_gates:
        alerts.append(
            {
                "severity": "blue",
                "title": f"{pending_gates} session(s) waiting on an ad gate",
                "detail": "Guests paused at a mid-session or end-of-session sponsor ad.",
            }
        )

    currency = (
        frappe.db.get_value("Payment Transaction", {"status": "Successful"}, "currency")
        or frappe.db.get_default("currency")
        or "TZS"
    )

    return {
        "routers": routers,
        "aps": aps,
        "active_clients": active_clients,
        "trend": trend,
        "plan_mix": plan_mix,
        "recent_sessions": recent_sessions,
        "alerts": alerts,
        "currency": currency,
        "generated_at": str(now),
        "summary": {
            "routers_total": len(routers),
            "routers_online": sum(1 for r in routers if (r.status or "") == "Online"),
            "aps_total": len(aps),
            "aps_online": sum(1 for ap in aps if (ap.status or "") == "Online"),
            "active_clients": len(active_clients),
            "active_sessions": len(open_sessions),
            "sessions_today": sessions_today,
            "active_vouchers": len(vouchers),
            "revenue_today": revenue_today,
            "revenue_week": revenue_week,
            "data_today_gb": data_today_gb,
            "ghost_clients": len(ghost_clients),
            "offline_routers": len(offline_routers),
            "offline_aps": len(offline_aps),
            "pending_gates": pending_gates,
        },
    }


@frappe.whitelist()
def kick_client(mac_address, nas_device_name):
    router = frappe.get_doc("Nas Device", nas_device_name)
    if not router.vpn_ip_address:
        frappe.throw("Router does not have a VPN IP Address configured.")

    try:
        import paramiko

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(hostname=router.vpn_ip_address, username="root", timeout=5)
        stdin, stdout, stderr = ssh.exec_command(f"ndsctl deauth {mac_address}")
        output = stdout.read().decode("utf-8")
        ssh.close()

        # Remove from active clients immediately for fast UI feedback
        frappe.db.delete("Hotspot Active Client", {"mac_address": mac_address})
        frappe.db.commit()
        return {
            "status": "success",
            "message": f"User {mac_address} kicked successfully.",
        }
    except Exception as e:
        frappe.log_error(title="Failed to kick client", message=str(e))
        frappe.throw(f"Failed to connect to router: {str(e)}")


@frappe.whitelist()
def run_speedtest(nas_device_name):
    router = frappe.get_doc("Nas Device", nas_device_name)
    if not router.vpn_ip_address:
        frappe.throw("Router does not have a VPN IP Address configured.")

    try:
        import paramiko
        import json
        import re

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(hostname=router.vpn_ip_address, username="root", timeout=10)

        # Phase 1: Smart MWAN Check
        stdin, stdout, stderr = ssh.exec_command("mwan3 status")
        mwan_out = stdout.read().decode("utf-8")
        mwan_err = stderr.read().decode("utf-8")

        results = []

        if "not found" in mwan_out or "not found" in mwan_err or not mwan_out.strip():
            # Fallback: Single ISP Router
            stdin, stdout, stderr = ssh.exec_command("/usr/bin/speedtest-go --json")
            output = stdout.read().decode("utf-8")
            try:
                data = json.loads(output)
                server = data.get("servers", [{}])[0]
                user_info = data.get("user_info", {})
                results.append(
                    {
                        "interface": "wan",
                        "status": "Online",
                        "isp": user_info.get("Isp", "Unknown ISP"),
                        "ping": round(server.get("latency", 0) / 1000000, 1),
                        "download_mbps": round(server.get("dl_speed", 0) / 125000, 1),
                        "upload_mbps": round(server.get("ul_speed", 0) / 125000, 1),
                    }
                )
            except Exception as e:
                frappe.log_error(
                    title="Speedtest Parse Error", message=f"{str(e)}\nOutput: {output}"
                )
                frappe.throw(f"Failed to parse speedtest output. Error: {str(e)}")
        else:
            # Smart MWAN Multi-ISP Mode
            import re
            ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
            mwan_clean = ansi_escape.sub('', mwan_out)
            
            lines = mwan_clean.splitlines()
            ips_to_test = []
            for line in lines:
                match = re.search(r"interface (\S+) is (online|offline)", line)
                if match:
                    iface = match.group(1)
                    status = match.group(2)

                    if iface.endswith("6"):
                        continue  # Skip IPv6 duplicate interfaces

                    if status == 'offline':
                        results.append({
                            "interface": iface,
                            "status": "Offline",
                            "isp": "Disconnected / Down",
                            "ping": 0,
                            "download_mbps": 0,
                            "upload_mbps": 0
                        })
                    elif status == 'online':
                        # Phase 2: IP Resolution
                        stdin, stdout, stderr = ssh.exec_command(f"ifstatus {iface}")
                        ifstatus_out = stdout.read().decode('utf-8')
                        try:
                            ifstatus_json = json.loads(ifstatus_out)
                            ip = None
                            if "ipv4-address" in ifstatus_json and len(ifstatus_json["ipv4-address"]) > 0:
                                ip = ifstatus_json["ipv4-address"][0].get("address")
                                
                            if ip:
                                ips_to_test.append({"interface": iface, "ip": ip})
                            else:
                                results.append({
                                    "interface": iface,
                                    "status": "Error",
                                    "isp": "No IPv4 Address Found",
                                    "ping": 0, "download_mbps": 0, "upload_mbps": 0
                                })
                        except Exception as e:
                            results.append({
                                "interface": iface,
                                "status": "Error",
                                "isp": f"ifstatus Parse Error: {str(e)}",
                                "ping": 0, "download_mbps": 0, "upload_mbps": 0
                            })
                            
            # Phase 3: Parallel Speedtest Execution (Prevents Timeout!)
            executions = []
            for item in ips_to_test:
                ip = item["ip"]
                iface = item["interface"]
                # paramiko exec_command is non-blocking until .read() is called
                stdin, stdout, stderr = ssh.exec_command(f"/usr/bin/speedtest-go --json --source={ip}")
                executions.append({
                    "interface": iface,
                    "stdout": stdout,
                    "stderr": stderr
                })
                
            # Phase 4: Wait and Collect Results
            for exec_data in executions:
                iface = exec_data["interface"]
                try:
                    # This will block only until this specific test finishes
                    st_output = exec_data["stdout"].read().decode('utf-8')
                    if not st_output.strip():
                        err_out = exec_data["stderr"].read().decode('utf-8')
                        raise Exception(f"Empty output. Stderr: {err_out}")
                        
                    st_data = json.loads(st_output)
                    server = st_data.get("servers", [{}])[0]
                    user_info = st_data.get("user_info", {})
                    
                    results.append({
                        "interface": iface,
                        "status": "Online",
                        "isp": user_info.get("Isp", "Unknown ISP"),
                        "ping": round(server.get("latency", 0) / 1000000, 1),
                        "download_mbps": round(server.get("dl_speed", 0) / 125000, 1),
                        "upload_mbps": round(server.get("ul_speed", 0) / 125000, 1)
                    })
                except Exception as st_err:
                    results.append({
                        "interface": iface,
                        "status": "Error",
                        "isp": f"Speedtest Failed: {str(st_err)}",
                        "ping": 0,
                        "download_mbps": 0,
                        "upload_mbps": 0
                    })
                    
        ssh.close()
        return {"status": "success", "results": results}

    except Exception as e:
        frappe.log_error(title="Failed to run speedtest", message=str(e))
        frappe.throw(f"Speedtest failed: {str(e)}")


@frappe.whitelist()
def get_sessions_today():
    today = getdate(now_datetime())
    today_start = f"{today} 00:00:00"
    return frappe.db.count("Hotspot Session", {"start_time": (">=", today_start)})


@frappe.whitelist()
def get_revenue_today():
    today = getdate(now_datetime())
    today_start = f"{today} 00:00:00"
    return _payment_total(today_start)


@frappe.whitelist()
def get_revenue_week():
    today = getdate(now_datetime())
    week_start = f"{add_days(today, -6)} 00:00:00"
    return _payment_total(week_start)


@frappe.whitelist()
def get_data_today_gb():
    today = getdate(now_datetime())
    today_start = f"{today} 00:00:00"
    data_row = frappe.db.sql(
        """
        select coalesce(sum(total_mb), 0)
        from `tabHotspot Session`
        where start_time >= %s
        """,
        (today_start,),
    )
    return round(flt(data_row[0][0]) / 1024, 2)


@frappe.whitelist()
def get_ghost_clients():
    active_clients = frappe.get_all("Hotspot Active Client", fields=["mac_address"])
    vouchers = frappe.get_all(
        "Hotspot Voucher", filters={"status": "Active"}, fields=["device_mac"]
    )
    voucher_macs = {v.device_mac for v in vouchers if v.device_mac}
    return sum(1 for c in active_clients if c.mac_address not in voucher_macs)


@frappe.whitelist()
def get_pending_gates():
    return frappe.db.count(
        "Hotspot Session", {"session_status": "Open", "gate_state": ["in", ["Mid Pending", "End Pending"]]}
    )


@frappe.whitelist()
def get_network_trend():
    now = now_datetime()
    today = getdate(now)
    week_start = f"{add_days(today, -6)} 00:00:00"

    session_rows = frappe.db.sql(
        """
        select date(start_time) as day,
               count(*) as sessions,
               coalesce(sum(total_mb), 0) as data_mb
        from `tabHotspot Session`
        where start_time >= %s
        group by date(start_time)
        """,
        (week_start,),
        as_dict=True,
    )
    revenue_rows = frappe.db.sql(
        """
        select date(coalesce(completed_on, creation)) as day,
               coalesce(sum(amount), 0) as revenue
        from `tabPayment Transaction`
        where status = 'Successful'
          and coalesce(completed_on, creation) >= %s
        group by date(coalesce(completed_on, creation))
        """,
        (week_start,),
        as_dict=True,
    )
    session_by_day = {str(row.day): row for row in session_rows}
    revenue_by_day = {str(row.day): row for row in revenue_rows}

    labels = []
    sessions = []
    revenue = []
    for offset in range(7):
        day = add_days(today, offset - 6)
        key = str(day)
        sr = session_by_day.get(key)
        rr = revenue_by_day.get(key)
        labels.append(day.strftime("%a"))
        sessions.append(sr.sessions if sr else 0)
        revenue.append(flt(rr.revenue) if rr else 0)

    return {
        "labels": labels,
        "datasets": [
            {"name": "Sessions", "values": sessions},
            {"name": "Revenue", "values": revenue},
        ],
    }


@frappe.whitelist()
def get_data_used_trend():
    now = now_datetime()
    today = getdate(now)
    week_start = f"{add_days(today, -6)} 00:00:00"

    session_rows = frappe.db.sql(
        """
        select date(start_time) as day,
               coalesce(sum(total_mb), 0) as data_mb
        from `tabHotspot Session`
        where start_time >= %s
        group by date(start_time)
        """,
        (week_start,),
        as_dict=True,
    )
    session_by_day = {str(row.day): row for row in session_rows}

    labels = []
    data_gb = []
    for offset in range(7):
        day = add_days(today, offset - 6)
        key = str(day)
        sr = session_by_day.get(key)
        labels.append(day.strftime("%a"))
        data_gb.append(round(flt(sr.data_mb) / 1024, 2) if sr else 0)

    return {
        "labels": labels,
        "datasets": [{"name": "Data (GB)", "values": data_gb}],
    }
