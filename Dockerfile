# Usar una imagen base ligera de Python
FROM python:3.11-slim-bookworm

# Instalar uv directamente desde la imagen oficial
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Copiar el archivo del proyecto primero para aprovechar la caché de Docker
COPY pyproject.toml ./

# Generar el lockfile e instalar las dependencias a nivel de sistema
RUN uv lock && uv pip install --system -r pyproject.toml

# Copiar el resto del código
COPY main.py .

# Exponer el puerto
EXPOSE 8000

# Ejecutar el servidor
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]