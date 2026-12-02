FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY redmine_mcp_interface.py redmine_mcp_server.py redmine_attachments.py \
     redmine_attachment_tools.py redmine_project_tools.py redmine_relation_tools.py ./

EXPOSE 8000

CMD ["python", "redmine_mcp_interface.py"]
