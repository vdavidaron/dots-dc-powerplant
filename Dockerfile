FROM python:3.13

RUN mkdir /app/
WORKDIR /app

COPY src/Powerplantservice src/Powerplantservice
COPY pyproject.toml ./
COPY README.md ./
RUN pip install ./

ENTRYPOINT python3 src/Powerplantservice/powerplantservice.py