import pinggy
import time

print("Conectando a Pinggy...")

# Abre el túnel al puerto 8000 de tu Django
# Pinggy puede generar varias URLs, tomamos la primera (usualmente la de HTTPS)
tunnel = pinggy.start_tunnel(forwardto="localhost:8000")

print("=" * 60)
print(f"Tu URL pública es: {tunnel.urls[0]}")
print("=" * 60)
print("Deja esta ventana abierta mientras haces las pruebas.")
print("Presiona Ctrl+C para cerrar el túnel.")

try:
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    print("\nCerrando túnel...")