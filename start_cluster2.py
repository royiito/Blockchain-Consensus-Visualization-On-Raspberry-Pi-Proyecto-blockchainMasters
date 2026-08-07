"""
start_cluster.py
================
Arranca TODO el clúster desde UNA sola terminal, con regla de
TODO-O-NADA: si un solo nodo falla, no se inicia ninguno.

Secuencia:
  1. VERIFICACIÓN (paralela) de todos los nodos:
       - puerto 22 abierto
       - login SSH correcto
       - existe el venv BlockchainInABoxN
       - existe server.py
     Si CUALQUIER nodo falla -> se aborta y no se levanta nada.
  2. ARRANQUE simultáneo de server.py en todos los nodos.
  3. CONFIRMACIÓN: si algún server.py muere en los primeros segundos,
     se detiene el clúster completo.
  4. Ctrl+C cierra el cluster completo.

Los nodos objetivo son, por defecto, los que aparecen en
connections_dict de network_struc.json (la topología real).

Uso:
    python start_cluster.py
    python start_cluster.py --topology-only
    python start_cluster.py --nodes mypi1 mypi2 mypi3
    python start_cluster.py --app
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko


# ── Colores ────────────────────────────────────────────────────────
if os.name == "nt":
    os.system("")  # habilita ANSI en la consola de Windows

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

GRACE_SECONDS = 5  # margen para detectar un server.py que muere al nacer


def log(tag, msg, colour=CYAN):
    with PRINT_LOCK:
        print(f"{colour}{BOLD}[{tag:>8}]{RESET} {msg}", flush=True)


# ── Configuración ──────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def load_config():
    with open(os.path.join(SCRIPT_DIR, "network_struc.json"), "r") as f:
        return json.load(f)


def load_ips():
    """Mapa hostname -> IP fija, desde ip_address.json. Vacio si no existe."""
    try:
        with open(os.path.join(SCRIPT_DIR, "ip_address.json"), "r") as f:
            return json.load(f)
    except Exception:
        return {}


IP_MAP = load_ips()


def node_number(hostname):
    m = re.search(r"(\d+)$", hostname)
    return int(m.group(1)) if m else None


def venv_name(hostname):
    return f"BlockchainInABox{node_number(hostname)}"


# ── Fase 1: verificación ───────────────────────────────────────────
def find_address(hostname, timeout=1.5):
    """
    Prueba en orden hasta que una responda en el puerto 22:
      1. <hostname>.local  (mDNS)
      2. <hostname>        (DNS / NetBIOS)
      3. la IP fija de ip_address.json
    Devuelve (direccion, metodo) o (None, None).
    """
    candidatos = [(f"{hostname}.local", "mDNS"), (hostname, "nombre")]
    ip = IP_MAP.get(hostname)
    if ip:
        candidatos.append((ip, "IP fija"))

    for target, metodo in candidatos:
        try:
            with socket.create_connection((target, 22), timeout=timeout):
                return target, metodo
        except OSError:
            continue
    return None, None


def preflight(hostname, username, password):
    """
    Verifica un nodo sin arrancar nada.
    Devuelve (client, address) si todo está listo, o (None, motivo).
    """
    if node_number(hostname) is None:
        return None, "nombre de host sin número de nodo"

    address, metodo = find_address(hostname)
    if address is None:
        ip = IP_MAP.get(hostname, "sin IP en ip_address.json")
        return None, f"sin respuesta en el puerto 22, ni por nombre ni por IP ({ip})"

    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            address, port=22, username=username, password=password,
            timeout=10, banner_timeout=15, auth_timeout=15,
            allow_agent=False, look_for_keys=False,
        )
    except paramiko.AuthenticationException:
        return None, "usuario o contraseña incorrectos"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"

    venv = venv_name(hostname)
    check = f"test -f {venv}/bin/activate && test -f server.py"
    try:
        _, stdout, _ = client.exec_command(check, timeout=15)
        if stdout.channel.recv_exit_status() != 0:
            client.close()
            return None, f"falta {venv}/bin/activate o server.py en el home"
    except Exception as e:
        client.close()
        return None, f"verificación fallida: {type(e).__name__}: {e}"

    return client, f"{address} via {metodo}"


# ── Fase 2: arranque ───────────────────────────────────────────────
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
        rest = channel.recv(65536)
        if rest:
            with PRINT_LOCK:
                for line in rest.decode("utf-8", "replace").splitlines():
                    print(f"{prefix} {line}", flush=True)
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
        description="Arranca el clúster de Raspberry Pi (todo o nada)."
    )
    ap.add_argument("--nodes", nargs="+", help="Subconjunto explícito de nodos")
    ap.add_argument("--topology-only", action="store_true",
                    help="Usar solo los nodos cableados en connections_dict")
    ap.add_argument("--app", action="store_true",
                    help="Lanzar tambien app.py al final (por defecto NO)")
    args = ap.parse_args()

    cfg = load_config()
    username = cfg.get("universal_username", "raspberry-node")
    password = cfg.get("universal_password", "")

    if args.nodes:
        hostnames = args.nodes
    elif args.topology_only:
        hostnames = list(cfg.get("connections_dict", {}).keys()) \
                    or cfg.get("hostnames", [])
    else:
        hostnames = cfg.get("hostnames", [])

    # Aviso: nodos encendidos pero sin conexiones definidas en la topología
    wired = set(cfg.get("connections_dict", {}).keys())
    if wired:
        sueltos = [h for h in hostnames if h not in wired]
    else:
        sueltos = []

    if not hostnames:
        log("MAIN", "No hay nodos configurados en network_struc.json.", RED)
        sys.exit(1)

    colours = {h: NODE_COLORS[i % len(NODE_COLORS)]
               for i, h in enumerate(hostnames)}

    print()
    print(SEP)
    print(f"{BOLD}  ARRANQUE DEL CLÚSTER BLOCKCHAIN{RESET}")
    print(f"  Nodos requeridos: {len(hostnames)}   Usuario: {username}")
    print(f"  {GRAY}Modo todo-o-nada: si uno falla, no arranca ninguno.{RESET}")
    print(SEP)
    print()

    if sueltos:
        log("MAIN", f"Sin conexiones en connections_dict: {', '.join(sueltos)}", YELLOW)
        log("MAIN", "Van a minar aislados. Revisa la topología.", YELLOW)
        print()

    # ── Fase 1 ─────────────────────────────────────────────────────
    log("MAIN", f"Verificando {len(hostnames)} nodos en paralelo …")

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
                log(hostname, info, RED)

    if broken:
        print()
        print(SEP)
        print(f"{RED}{BOLD}  ABORTADO — {len(broken)} de {len(hostnames)} nodos no están listos{RESET}")
        print(SEP)
        for h, reason in sorted(broken):
            print(f"    {RED}✘{RESET} {h:<8} {GRAY}{reason}{RESET}")
        print()
        print(f"  {YELLOW}No se inició ningún servidor.{RESET}")
        print(f"  {GRAY}Corrige los nodos de arriba y vuelve a ejecutar.{RESET}")
        print(SEP)
        print()
        shutdown(ready)
        sys.exit(1)

    print()
    log("MAIN", f"{len(ready)}/{len(hostnames)} nodos verificados. Arrancando …", GREEN)
    print()

    # ── Fase 2 ─────────────────────────────────────────────────────
    for entry in ready:
        entry["channel"], entry["thread"] = launch_server(
            entry["client"], entry["host"], colours[entry["host"]]
        )

    # ── Fase 3: confirmar que ninguno murió al arrancar ────────────
    time.sleep(GRACE_SECONDS)
    died = [e["host"] for e in ready if e["channel"].exit_status_ready()]

    if died:
        print()
        print(SEP)
        print(f"{RED}{BOLD}  ABORTADO — server.py terminó en: {', '.join(sorted(died))}{RESET}")
        print(f"  {YELLOW}Se detiene el clúster completo.{RESET}")
        print(SEP)
        print()
        shutdown(ready)
        sys.exit(1)

    print()
    print(SEP)
    print(f"{GREEN}{BOLD}  CLÚSTER ARRIBA — {len(ready)} nodos corriendo{RESET}")
    print(SEP)
    print()

    # ── app.py ─────────────────────────────────────────────────────
    app_process = None
    if args.app:
        app_path = os.path.join(SCRIPT_DIR, "app.py")
        if os.path.exists(app_path):
            log("MAIN", "Iniciando app.py …")
            app_process = subprocess.Popen([sys.executable, app_path], cwd=SCRIPT_DIR)
            log("MAIN", f"app.py corriendo (PID {app_process.pid})", GREEN)
        else:
            log("MAIN", "app.py no encontrado, se omite.", YELLOW)

    log("MAIN", "Ctrl+C para detener todo.", CYAN)

    # ── Vigilancia: si un nodo se cae, se cierra el clúster ────────
    try:
        while True:
            time.sleep(1)
            fallen = [e["host"] for e in ready if e["channel"].exit_status_ready()]
            if fallen:
                print()
                log("MAIN", f"Nodo(s) caído(s): {', '.join(sorted(fallen))}", RED)
                log("MAIN", "Deteniendo el clúster completo …", YELLOW)
                shutdown(ready, app_process)
                sys.exit(1)
    except KeyboardInterrupt:
        print()
        log("MAIN", "Cerrando …", YELLOW)
        shutdown(ready, app_process)
        log("MAIN", "Todo cerrado.", GREEN)


if __name__ == "__main__":
    main()
