# Đổi giọng /live sang giọng clone (RVC). Cần card NVIDIA, xem docker-compose.yml.
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Applio 3.7.2: engine RVC thời gian thực.
ADD https://github.com/IAHispano/Applio.git#445b0f628ad2481415871325b7012d01cc9b52bc applio

# Model phụ dùng chung cho mọi giọng. Model GIỌNG thì không nằm ở đây: nó được
# mount từ ./voicemodel lúc chạy.
ADD --checksum=sha256:8544427eebbf2baef6213cc9a05057e46961617a8e5bd96975a0d42da6a09059 \
    https://huggingface.co/IAHispano/Applio/resolve/main/Resources/predictors/fcpe.pt \
    applio/rvc/models/predictors/fcpe.pt
ADD --checksum=sha256:d8dd400e054ddf4e6be75dab5a2549db748cc99e756a097c496c099f65a4854e \
    https://huggingface.co/IAHispano/Applio/resolve/main/Resources/embedders/contentvec/pytorch_model.bin \
    applio/rvc/models/embedders/contentvec/pytorch_model.bin
ADD --checksum=sha256:2ddde063b795d38d9051a7215a092fecf4cfe148b54251e38de51d88d356898b \
    https://huggingface.co/IAHispano/Applio/resolve/main/Resources/embedders/contentvec/config.json \
    applio/rvc/models/embedders/contentvec/config.json

COPY server.py .

CMD ["python", "server.py"]
