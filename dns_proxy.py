import socket
import threading

UPSTREAM = ("1.1.1.1", 53)

def relay(sock, data, addr):
    up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    up.settimeout(5)
    try:
        up.sendto(data, UPSTREAM)
        resp, _ = up.recvfrom(4096)
        sock.sendto(resp, addr)
    except Exception:
        pass
    finally:
        up.close()

def serve(sock):
    while True:
        data, addr = sock.recvfrom(4096)
        threading.Thread(target=relay, args=(sock, data, addr), daemon=True).start()

sock4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock4.bind(("127.0.0.1", 53))

sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
sock6.bind(("::1", 53))

threading.Thread(target=serve, args=(sock4,), daemon=True).start()
serve(sock6)
