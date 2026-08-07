"""
start_cluster.py
================
Arranca el clúster dinámico de Raspberry Pi.

Manejo de tolerancia a fallos:
  1. Escanea todos los nodos configurados en network_struc.json.
  2. Filtra e informa cuáles Raspberry Pi están disponibles y cuáles caídas.
  3. Adapta la topología (connections_dict) considerando ÚNICAMENTE las Pis encendidas.
  4. Sincroniza la nueva estructura de red en los nodos activos.
  5. Arranca el cluster sin la regla de 'todo o nada'.
  6. Si un nodo se cae durante la ejecución, el resto continúa trabajando.
"""

import argparse
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko


# ── Colores para la consola ───────────────────────────────────────
if os.name == "nt":
    os.system("")  # Habilita ANSI en la consola de Windows

GREEN, RED, YELLOW, CYAN, GRAY = (
    "\033[92m", "\033[91m", "\033[93m", "\033[96m", "\033[90m",
)
BOLD, RESET = "\033[1m", "\033[0m"
SEP = f"{CYAN}{'─' * 62}{RESET}"

NODE_COLORS = [
    "\033[92m", "\033[93m", "\033[94m", "\033[95m",
    "\033[96m", "\033[91m", "\033[97m",
]

PRINT_LOCK = threading.Lock()
GRACE_SECONDS = 5  # Margen para evaluar el arranque inicial


def log(tag, msg, colour=CYAN):
    with PRINT_LOCK:
        print(f"{colour}{BOLD}[{tag:>8}]{RESET} {msg}", flush=True)


# ── Configuración ──────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def load_config():
    with open(os.path.join(SCRIPT_DIR, "network_struc.json"), "r") as f:
        return json.load(f)


def save_config(config_data):
    with open(os.path.join(SCRIPT_DIR, "network_struc.json"), "w") as f:
        json.dump(config_data, f, indent=4)


def node_number(hostname):
    m = re.search(r"(\d+)$", hostname)
    return int(m.group(1)) if m else None


def venv_name(hostname):
    return f"BlockchainInABox{node_number(hostname)}"


# ── Generador Dinámico de Topología ───────────────────────────────
def generate_topology_connections(topo_type, hostnames):
    hosts = sorted(hostnames)
    n = len(hosts)
    conns = {h: [] for h in hosts}

    if n == 0:
        return conns

    if topo_type == "circle":
        for i in range(n):
            conns[hosts[i]].append(hosts[(i + 1) % n])

    elif topo_type == "star":
        center = hosts[0]
        conns[center] = hosts[1:]
        for i in range(1, n):
            conns[hosts[i]].append(center)

    elif topo_type == "grid":
        cols = math.ceil(math.sqrt(n))
        for i in range(n):
            if (i + 1) % cols != 0 and (i + 1) < n:
                conns[hosts[i]].append(hosts[i + 1])
                conns[hosts[i + 1]].append(hosts[i])
            if (i + cols) < n:
                conns[hosts[i]].append(hosts[i + cols])
                conns[hosts[i + cols]].append(hosts[i])

    return conns


# ── Fase 1: Verificación SSH (Preflight) ──────────────────────────
def find_address(hostname, timeout=1.5):
    for target in (f"{hostname}.local", hostname):
        try:
            with socket.create_connection((target, 22), timeout=timeout):
                return target
        except OSError:
            continue
    return None


def preflight(hostname, username, password):
    if node_number(hostname) is None:
        return None, "nombre de host sin número de nodo"

    address = find_address(hostname)
    if address is None:
        return None, "sin respuesta en el puerto 22 (apagada o fuera de red)"

    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            address, port=22, username=username, password=password,
            timeout=5, banner_timeout=10, auth_timeout=10,
            allow_agent=False, look_for_keys=False,
        )
    except paramiko.AuthenticationException:
        return None, "usuario o contraseña incorrectos"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"

    venv = venv_name(hostname)
    check = f"test -f {venv}/bin/activate && test -f server.py"
    try:
        _, stdout, _ = client.exec_command(check, timeout=10)
        if stdout.channel.recv_exit_status() != 0:
            client.close()
            return None, f"falta {venv}/bin/activate o server.py en el home"
    except Exception as e:
        client.close()
        return None, f"verificación fallida: {type(e).__name__}: {e}"

    return client, address


# ── Sincronizar network_struc.json en cada Pi disponible ─────────
def sync_config_to_node(entry, local_config_path):
    client = entry["client"]
    try:
        sftp = client.open_sftp()
        sftp.put(local_config_path, "network_struc.json")
        sftp.close()
    except Exception as e:
        log(entry["host"], f"Error actualizando network_struc.json: {e}", YELLOW)


# ── Fase 2: Ejecución remota ──────────────────────────────────────
def stream_output(channel, hostname, colour):
    prefix = f"{colour}{BOLD}[{hostname:>8}]{RESET}"
    try:
        while not channel.exit_status_ready():
            if channel.recv_ready():
                data = channel.recv(4096).decode("utf-8", "replace")
                with PRINT_LOCK:
                    for line in data.splitlines():
                        print(f"{prefix} {line}", flush=True)
            if channel.recv_stderr_ready():
                data = channel.recv_stderr(4096).decode("utf-8", "replace")
                with PRINT_LOCK:
                    for line in data.splitlines():
                        print(f"{prefix} {YELLOW}{line}{RESET}", flush=True)
            time.sleep(0.2)
    except Exception:
        pass


def launch_server(client, hostname, colour):
    venv = venv_name(hostname)
    command = f"source {venv}/bin/activate && python server.py"
    channel = client.get_transport().open_session()
    channel.get_pty()
    channel.exec_command(command)
    t = threading.Thread(
        target=stream_output, args=(channel, hostname, colour), daemon=True
    )
    t.start()
    return channel, t


def shutdown(connections, app_process=None):
    if app_process:
        try:
            app_process.terminate()
        except Exception:
            pass
    for entry in connections:
        client = entry.get("client")
        channel = entry.get("channel")
        try:
            if channel:
                channel.close()
            if client:
                client.close()
        except Exception:
            pass


# ── Main ───────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(
        description="Arranca el clúster tolerante a fallos de Raspberry Pi."
    )
    ap.add_argument("--nodes", nargs="+", help="Subconjunto explícito de nodos")
    ap.add_argument("--app", action="store_true",
                    help="Lanzar también app.py al final")
    args = ap.parse_args()

    cfg = load_config()
    username = cfg.get("universal_username", "raspberry-node")
    password = cfg.get("universal_password", "")
    all_configured_hostnames = cfg.get("hostnames", [])
    network_type = cfg.get("network_type", "circle")

    hostnames = args.nodes if args.nodes else all_configured_hostnames

    if not hostnames:
        log("MAIN", "No hay nodos configurados en network_struc.json.", RED)
        sys.exit(1)

    print()
    print(SEP)
    print(f"{BOLD}  ARRANQUE DEL CLÚSTER BLOCKCHAIN (TOLERANTE A FALLOS){RESET}")
    print(f"  Nodos a escanear: {len(hostnames)} | Tipo red: {network_type}")
    print(SEP)
    print()

    # ── Fase 1: Escaneo y Verificación ─────────────────────────────
    log("MAIN", f"Escaneando {len(hostnames)} nodos en paralelo …")

    ready, broken = [], []
    with ThreadPoolExecutor(max_workers=len(hostnames)) as pool:
        futures = {
            pool.submit(preflight, h, username, password): h
            for h in hostnames
        }
        for fut, hostname in futures.items():
            client, info = fut.result()
            if client:
                ready.append({"host": hostname, "client": client,
                              "address": info, "channel": None})
                log(hostname, f"listo  {GRAY}({info}){RESET}", GREEN)
            else:
                broken.append((hostname, info))
                log(hostname, f"omitido  {GRAY}({info}){RESET}", YELLOW)

    # Evaluar si hay nodos disponibles
    if not ready:
        print()
        print(SEP)
        print(f"{RED}{BOLD}  ABORTADO — Ningún nodo respondió correctamente.{RESET}")
        print(SEP)
        sys.exit(1)

    # ── Ajuste dinámico de topología ──────────────────────────────
    active_hostnames = [e["host"] for e in ready]
    new_connections = generate_topology_connections(network_type, active_hostnames)

    cfg["hostnames"] = active_hostnames
    cfg["connections_dict"] = new_connections
    
    local_cfg_path = os.path.join(SCRIPT_DIR, "network_struc.json")
    save_config(cfg)

    print()
    print(SEP)
    print(f"{GREEN}{BOLD}  NODOS ACTIVOS: {len(ready)} / {len(hostnames)}{RESET}")
    if broken:
        print(f"  {YELLOW}Nodos omitidos/caídos: {', '.join([h for h, _ in broken])}{RESET}")
    print(SEP)
    print()

    log("MAIN", "Sincronizando topología con los nodos activos ...")
    for entry in ready:
        sync_config_to_node(entry, local_cfg_path)

    # ── Fase 2: Arranque de servidores ────────────────────────────
    colours = {h: NODE_COLORS[i % len(NODE_COLORS)] for i, h in enumerate(active_hostnames)}
    log("MAIN", f"Arrancando server.py en los {len(ready)} nodos listos …", GREEN)

    for entry in ready:
        entry["channel"], entry["thread"] = launch_server(
            entry["client"], entry["host"], colours[entry["host"]]
        )

    time.sleep(GRACE_SECONDS)

    # ── Lanzar app.py si se solicita ──────────────────────────────
    app_process = None
    if args.app:
        app_path = os.path.join(SCRIPT_DIR, "app.py")
        if os.path.exists(app_path):
            log("MAIN", "Iniciando app.py …")
            app_process = subprocess.Popen([sys.executable, app_path], cwd=SCRIPT_DIR)
            log("MAIN", f"app.py corriendo (PID {app_process.pid})", GREEN)

    log("MAIN", "SISTEMA OPERATIVO. Presiona Ctrl+C para detener.", CYAN)

    # ── Vigilancia Tolerante a Fallos ──────────────────────────────
    try:
        while True:
            time.sleep(1)
            for entry in list(ready):
                if entry["channel"].exit_status_ready():
                    log("ALERTA", f"El nodo {entry['host']} se desconectó o finalizó.", RED)
                    ready.remove(entry)

            if not ready:
                log("MAIN", "Todos los nodos activos se han desconectado.", RED)
                break
    except KeyboardInterrupt:
        print()
        log("MAIN", "Cerrando clúster ...", YELLOW)
        shutdown(ready, app_process)
        log("MAIN", "Todo cerrado correctamente.", GREEN)


if __name__ == "__main__":
    main()