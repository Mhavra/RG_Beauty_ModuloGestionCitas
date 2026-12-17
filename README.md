# RG_Beauty_ModuloGestionCitas
Integrantes:
Nayaret Larrondo
Lenin Moreno
Fram Salinas
Francisco Urquieta 

Aplicacion web desarrollada en Django (Python) y MySQL para la gestión de citas de la empresa RG Beauty Spa. El sistema permite a los clientes registrarse, visualizar servicios, agendar citas validando la disponibilidad real del profesional, y gestionar sus reservas. Incluye un panel de administración personalizado para la dueña del salón, control de estados de citas y registro de pagos/abonos.

## Requisitos previos

- Python 3.9+
- MySQL instalado y en ejecución

> **Importante:** 
> ```sql
> CREATE DATABASE rg_beauty_DB;
> ```

## Crear el entorno virtual

```bash
python -m venv env
```

## Activar el entorno virtual

### Linux / macOS

```bash
source env/bin/activate
```

### Windows (cmd)

```bat
env\Scripts\activate
```

### Windows (PowerShell)

```powershell
env\Scripts\Activate.ps1
```

## Instalar dependencias

Con el entorno virtual activado:

```bash
pip install -r requirements.txt
```

## Ejecutar el proyecto

```bash
python manage.py migrate
python manage.py runserver
```
## Entorno de pruebas
(el url que de se remplaza en .env)
```bash

En otra terminal DENTRO DEL ENTORNO, VSCODE

ngrok config add-authtoken ["TOKEN"]
ngrok http 127.0.0.1:8000 --url https://florist-rebound-shrill.ngrok-free.dev

RECORDAR CREAR A NIVEL DE MANAGE.PY
.env
run_dev.bat
```

Configurar la base de datos en RG_Beauty/settings.py (usuario, contraseña y nombre de la BD en MySQL).

Ejecutar migraciones: python manage.py makemigrations y python manage.py migrate

Crear superusuario: python manage.py createsuperuser

Correr el servidor: python manage.py runserver
