FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN python make_icons.py
EXPOSE 10000
CMD ["python","-u","server.py"]
