FROM python:3.12-slim
LABEL io.modelcontextprotocol.server.name="io.github.shanstud/document-signer"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY document_signer_mcp.py server.py ./
COPY assets ./assets
RUN useradd --create-home appuser
USER appuser
ENV PORT=8000
EXPOSE 8000
ENTRYPOINT ["python", "server.py"]
