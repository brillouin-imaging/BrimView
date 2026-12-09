# Use a lightweight Python base image
FROM python:3.13-slim

# Set working directory
WORKDIR /app

# Install system deps
RUN apt-get update && apt-get install -y \
    build-essential \
    git \
    procps \
    && rm -rf /var/lib/apt/lists/*

# Copy your app code
COPY src/index.py /app/
COPY src/BrimView.png /app/src/
COPY BrimView-widgets /app/BrimView-widgets/
# Copy the files for the in-browser version of BrimView (pyodide)
COPY pyodide /app/pyodide/

# Install Python deps
RUN pip install --upgrade pip
# install the latest version of brimfile from GitHub (or override via --build-arg BRIMFILE_GIT_REF=...)
# and sync its matching zarr_file.js into BrimView-widgets and /app/pyodide before installing widgets
ARG BRIMFILE_GIT_REF=main
RUN git clone --tags https://github.com/brillouin-imaging/brimfile.git /tmp/brimfile \
  && git -C /tmp/brimfile checkout "${BRIMFILE_GIT_REF}" \
  && cp /tmp/brimfile/src/js/zarr_file.js /app/BrimView-widgets/brimview_widgets/zarr_file.js \
  && mkdir -p /app/pyodide \
  && cp /tmp/brimfile/src/js/zarr_file.js /app/pyodide/zarr_file.js \
  && pip install --no-cache-dir "/tmp/brimfile[export-tiff,remote-store]" \
  && rm -rf /tmp/brimfile
RUN pip install --no-cache-dir "./BrimView-widgets[processing, remote-store]"
RUN pip install --no-cache-dir psutil

# Expose port
EXPOSE 5006

# create a non root user
RUN useradd -m panel -d /home/panel
USER panel

ARG ADMIN_PASSWORD
ENV ADMIN_PASSWORD=$ADMIN_PASSWORD

# Start the Panel app
# see https://discourse.bokeh.org/t/understanding-the-allow-websocket-origin-option/10636 for allow-websocket-origin
CMD ["/bin/sh", "-c", "panel serve index.py --index=index\
  --liveness --liveness-endpoint healthz \
  --address 0.0.0.0 --port 5006 --allow-websocket-origin 'brimview.embl.org' \
  --admin --admin-password=$ADMIN_PASSWORD --admin-log-level debug \
  --static-dirs local=./pyodide \
  --global-loading-spinner \
  --num-procs 1 --num-threads 0 \
  --args from-docker"]