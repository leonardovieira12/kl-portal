FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN python make_icons.py && python -m py_compile server.py && python server.py --selftest
EXPOSE 10000
CMD ["python","-u","server.py"]
