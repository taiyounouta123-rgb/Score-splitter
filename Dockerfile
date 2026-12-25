FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 TESSDATA_PREFIX=/opt/tessdata
RUN apt-get update && apt-get install -y software-properties-common curl git ca-certificates \
 && add-apt-repository -y universe && apt-get update \
 && apt-get install -y python3 python3-venv default-jre-headless musescore3 xvfb xauth fonts-dejavu
# Audiveris (bản .deb chính thức, có sẵn Java riêng)
RUN mkdir -p /usr/share/desktop-directories \
 && curl -fL -o /tmp/a.deb https://github.com/Audiveris/audiveris/releases/download/5.11.0/Audiveris-5.11.0-ubuntu24.04-x86_64.deb \
 && apt-get install -y /tmp/a.deb && rm /tmp/a.deb
# Dữ liệu nhận dạng chữ trên bản nhạc
RUN mkdir -p /opt/tessdata && for l in eng ita; do \
 curl -fL -o /opt/tessdata/$l.traineddata https://raw.githubusercontent.com/tesseract-ocr/tessdata/4.1.0/$l.traineddata; done
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
COPY main.py .
EXPOSE 7860
CMD ["/opt/venv/bin/uvicorn","main:app","--host","0.0.0.0","--port","7860"]
