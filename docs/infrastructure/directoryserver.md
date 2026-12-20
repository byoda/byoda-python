# Setting up a BYODA network

While it is possible to set up your own BYODA network, it is not recommended. In general I believe the consolidation of various services in a single network is the right model. Still, you might disagree with that or you just might want to set up your own network for testing purposes so here are the instructions on setting up your own network.

A basic BYODA network has the following server roles:
- Postgres server as backend for the PowerDNS server
- A PowerDNS server
- An off-line root CA for the private keys of the network-root-ca of the network
- A BYODA Directory server hosting the 'network' APIs

The roles can all be co-located on a single server or you can
deploy them to multiple servers for additional resilience, scale, and security

## Set up a domain
You need a domain, we'll use 'somecooldomain.net' as example here. You'll have to register the domain with a domain registrar (like [hover.com](https://www.hover.com/)) and create NS and A records that point to the public IP address of your server.

## Set up a Postgres server

The Postgres server is the storage backend for the PowerDNS DNS server
```bash

# Install docker from the official docker repo
sudo apt-get remove docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin
sudo mkdir -m 0755 -p /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian\
  $(lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin

mkdir -p ~/.secrets
chmod 700 ~/.secrets

if [ ! -f ~/.secrets/postgres.password ]; then
  openssl rand -base64 32 | tr -dc _A-Z-a-z-0-9 | head -c ${1:-12} >~/.secrets/postgres.password
fi

export POSTGRES_PASSWORD=$(cat ~/.secrets/postgres.password)

# https://github.com/docker-library/postgres
POSTGRES_DIR=/var/lib/postgresql
sudo mkdir -p $POSTGRES_DIR/data
sudo chown -R 999:999 $POSTGRES_DIR/data

export DIRSERVER=$(curl -s http://ifconfig.me)

if [ ! -f ~/.secrets/sql_powerdns.password ]; then
  openssl rand -base64 32 | tr -dc _A-Z-a-z-0-9 | head -c ${1:-12} >~/.secrets/sql_powerdns.password
fi

export SQL_DNS_PASSWORD=$(cat ~/.secrets/sql_powerdns.password)

if [ ! -f ~/.secrets/pdns-admin.key ]; then
  openssl rand -base64 32 | tr -dc _A-Z-a-z-0-9 | head -c ${1:-12} >~/.secrets/pdns-admin.key
fi
```

## Set up a DNS server
The ACLs for the server should allow TCP/UDP port 53 from anywhere and port 9191 from trusted IPs. All other ports should be blocked for external traffic.


- Set up the name server

PowerDNS

```bash
PDNS_API_FILE=~/.secrets/powerdns-api.key
if [ ! -f ${PDNS_API_FILE} ]; then
  openssl rand -base64 32 | tr -dc _A-Z-a-z-0-9 | head -c ${1:-12} >${PDNS_API_FILE}
fi
PDNS_API_KEY=$(cat ${PDNS_API_FILE})

sudo systemctl disable --now systemd-resolved

if [ ! -f ~/.secrets/powerdns-api.key ]; then
  passgen -n 1 >${PDNS_API_FILE}
fi
API_KEY=$(cat ${PDNS_API_FILE})

PRIVATE_IP=$(ip route get $(ip route show 0.0.0.0/0 | grep -oP 'via \K\S+') | grep -oP 'src \K\S+')

sudo mkdir -p /etc/powerdns/pdns.d
cat <<EOF | sudo tee /etc/powerdns/pdns.conf
launch=
launch+=gpgsql
gpgsql-host=postgres
gpgsql-port=5432
gpgsql-dbname=byodadns
gpgsql-user=powerdns
gpgsql-password=${SQL_DNS_PASSWORD}
gpgsql-dnssec=yes
webserver=yes
webserver-address=0.0.0.0
webserver-allow-from=127.0.0.1,172.16.0.0/12,192.168.0.0/24
api=yes
api-key=${API_KEY}
EOF

# Here we bring up the containers for postgres, powerdns, and pdns-admin
docker compose -f byoda-python/docs/infrastructure/directory-compose.yml up -d

sudo apt-get -y install postgresql-client-common
sudo apt-get -y install postgresql-client

echo "*:*:postgres:postgres:${POSTGRES_PASSWORD}" >~/.pgpass
echo "*:*:byodadns:powerdns:${SQL_DNS_PASSWORD}" >>~/.pgpass
chmod 600 ~/.pgpass

cat >/tmp/byodadns.sql <<EOF
CREATE DATABASE byodadns;
CREATE USER powerdns PASSWORD '${SQL_DNS_PASSWORD}';
GRANT ALL ON DATABASE byodadns TO powerdns;
ALTER DATABASE byodadns OWNER TO powerdns;
EOF

psql -h localhost -U postgres -d postgres -f /tmp/byodadns.sql
rm /tmp/byodadns.sql

psql -h localhost -U powerdns -d byodadns -f docs/infrastructure/powerdns-schema.psql

```

Using  http://${DIRSERVER}:9191/login, create DNS zone for byoda.net with NS records for subdomains {accounts,services,members}.byoda.net


## Create your CA

Each network has the following secrets:
- Network Root CA: self-signed, store off-line
- Network Services CA: signed by Network Root CA, signs CSRs for the ServiceCA of each service in the network
- Network Accounts CA: signed by the Network Root CA, signs CSRs for pods/clients
- Network Data: Signed by Network Root CA, used to sign documents such as service schemas/data contracts so pods/clients can validate that the service is supported by the network

On a private server, preferably air-gapped:

```bash
cd ${BYODA_HOME}
git clone https://github.com/byoda/byoda-python
cd byoda-python
uv sync

BYODA_DOMAIN=somecooldomain.net

# This password is used for intermediate network CAs, not the network root CA
PASSWORD=$(passgen -n 1 -l 48)

export PYTHONPATH=${PYTHONPATH}:$(pwd)
export ROOT_DIR=/opt/byoda/dirserver
tools/create_network.py --debug --network ${BYODA_DOMAIN} --root-dir=${ROOT_DIR} --password ${PASSWORD} 2>&1 | tee /tmp/network.log
# Save the password for the root CA from the log message containing:
#   'Saving root CA using password'
# to your password manager like 1password, keepass2, lastpass etc.
# and them 'rm /tmp/network.log'

# copy all files except the private key for the root ca from the tempoarily
# not air-gapped server to the directory server
ssh ${DIRSERVER} "sudo mkdir ${BYODA_HOME}/{private,network-${BYODA_DOMAIN}}
ssh ${DIRSERVER} "sudo chown -R $USER ${BYODA_HOME}"
scp ~/.byoda/private/network-${BYODA_DOMAIN}-{accounts-ca,services-ca,data}.key \
     ${DIRSERVER}:${BYODA_HOME}/private/
scp ~/.byoda/network-${BYODA_DOMAIN} ${DIRSERVER}:${BYODA_HOME}/network-${BYODA_DOMAIN}
```
- Set up the directory server

This is the public server that exposes the APIs

Byoda code requires Python 3.14 and the 'uv' tool, ie. for Ubuntu:

```bash
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt-get -y install python3.14
curl -LsSf https://astral.sh/uv/install.sh | sh
```

or run a distribution that includes Python 3.14.

Install the Python dependencies:

```bash
uv sync --frozen
```

Clone the repo:
```bash
BYODA_HOME=/opt/byoda
sudo mkdir ${BYODA_HOME}
sudo chown -R $USER:$USER ${BYODA_HOME}
git clone https://github.com/byoda/byoda-python
cd byoda-python
cp config-sample.yml config.yml
```

Edit the config.yml, including the connection string for your Postgres server and run the directory server in a container

```bash
docker run -d   --name byoda-directory \
    --restart=unless-stopped \
    -p 8000:8000 \
    -e "LOGLEVEL=DEBUG" \
    -e "WORKERS=2" \
    -e "SERVER_NAME=dirserver.${BYODA_DOMAIN}" \
    -v /var/log/byoda:/var/log/byoda \
    -v ${BYODA_HOME}/dirserver:${BYODA_HOME}/dirserver \
    -v ${BYODA_HOME}/byoda-python/config.yml:${BYODA_HOME}/byoda-python/config.yml \
    byoda/byoda-directory:latest
```

We install angie as reverse proxy in for the directory server:

```bash
sudo apt install angie
sudo rm -f /etc/angie/conf.d/default.conf
sudo cp ${BYODA_HOME}/byoda-python/docs/files/dirserver-angie-virtualserver.conf /etc/angie/conf.d/default.conf

sed -i "s|{{ BYODA_HOME }}|${BYODA_HOME}|g" /etc/angie/conf.d/default.conf
sed -i "s|{{ BYODA_DIR }}|${BYODA_DIR}|g" /etc/angie/conf.d/default.conf
sed -i "s|{{ BYODA_DOMAIN }}|${BYODA_DOMAIN}|g" /etc/angie/conf.d/default.conf
```
Now angie is installed we can set the file permissions to user 'www-data'

```
sudo chmod 555 ${ROOT_DIR}/private
sudo chmod 444 ${ROOT_DIR}/private/*
sudo mkdir -p ${ROOT_DIR}/network-${BYODA_DOMAIN}/services
sudo chown -R www-data ${ROOT_DIR}/network-${BYODA_DOMAIN}/services
sudo chmod 755 ${ROOT_DIR}/network-${BYODA_DOMAIN}/services
```

You can't start ANGIE just yet as the directory server must have a trusted TLS cert/key. Set up a [Let's Encrypt](https://www.letsencrypt.org) install on the directory server. Please follow the instructions from Let's Encrypt on how to do this. I recommend adding a virtual server to angie for HTTP on port 80 for web-based verification of ownership of your domain and installing a cronjob to renew the cert/key periodically.

Now we just have to start angie and the directory server

```
sudo systemctl start dirserver angie
```

It is necessary to run a reverse proxy to support browser clients. Browsers do not use the root CA cert of the Byoda network so will refuse to connect to the pod directly. The convention is that clients can connect to:
https://proxy.<network-domain>/<service_id>/<member_id> to connect to the pod.

You will need to request an SSL certificate for 'proxy.<network-domain>'. Angie can be used as a reverse proxy with the following virtual server configuration:
```
server {
    listen       443 ssl backlog=16384 fastopen=4096 deferred reuseport default_server;
    http2 on;

    server_name  proxy.<network>;

    ssl_certificate /etc/letsencrypt/live/proxy.<network>/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/proxy.<network>/privkey.pem;

    ssl_protocols TLSv1.3 TLSv1.2;
    ssl_ecdh_curve X25519MLKEM768:X25519:secp384r1;

    ssl_verify_client off;

    proxy_ssl_verify_depth 3;
    proxy_ssl_server_name on;
    proxy_ssl_verify on;
    proxy_ssl_protocols TLSv1.3 TLSv1.2;
    proxy_ssl_conf_command Groups X25519MLKEM768;
    proxy_ssl_trusted_certificate /opt/byoda/dirserver/network-<network>/network-<network>-root-ca-cert.pem;

    location / {
        root   /var/www/wwwroot/proxy.<network>/;
        add_header X-Frame-Options DENY;
        add_header X-Content-Type-Options nosniff;
        add_header X-XSS-Protection "1; mode=block";
    }

    # example: curl https://86c8c2f0:<password>@proxy.byoda.net/4294929430/86c8c2f0-572e-4f58-a478-4037d2c9b94a/api/v1/pod/authtoken
    location ~ ^\/(?<service>\d+)\/(?<memberid>[\da-fA-F\-]+)\/(?<api>.*)$ {
        proxy_pass https://$memberid.members-$service.byoda.net/$api;
    }

    # example: curl https://5890cede:<password>@proxy.byoda.net/5890cede-6799-46f4-9357-986cd45f6909/api/v1/pod/authtoken
    location ~ ^\/(?<accountid>[\da-fA-F\-]+)\/(?<api>.*)$ {
        proxy_pass https://$accountid.accounts.byoda.net/$api;
    }


}
