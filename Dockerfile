# Linux environment for the tests and the lab.
# The repo is mounted at /app at run time, not copied, so code changes do not
# need a rebuild.
#
# iptables and ethtool are for the routers in labnet/.
# hping3 is here for experiment E7 only. SECURITY RULE (CLAUDE.md): it may only
# target containers on the isolated lab network.
FROM python:3.11-slim

# noninteractive: the iperf3 package otherwise asks a question during install.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        iproute2 iputils-ping tcpdump net-tools procps sysstat iperf3 hping3 \
        iptables ethtool \
    && rm -rf /var/lib/apt/lists/*

# The container runs as root; stop Python and pytest from leaving root-owned
# cache files in the mounted repo.
ENV PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS="-p no:cacheprovider"

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

CMD ["python", "-m", "pytest"]
