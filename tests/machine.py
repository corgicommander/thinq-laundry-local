"""A pretend machine. It uses other people's MQTT and HTTP code, and does things in the order seen on real ones."""

import asyncio
import base64
import json
import ssl
import tempfile
from pathlib import Path

import aiohttp
import paho.mqtt.client as paho
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from custom_components.thinq_laundry_local.certs import new_authority, sign_request

FRAMES = json.loads((Path(__file__).parent / "frames.json").read_text())  # from rethink's tests: recorded on real machines
MODELS = {"washer": "F3L2CYU__", "dryer": "RV13B6BSD_D_US_WIFI"}
DIDS = {"washer": "1f0c3a52-7a11-1f0d-a3b1-0123456789ab", "dryer": "2f0c3a52-7a11-1f0d-a3b1-0123456789ab"}
OLD = "AES128-SHA:ECDHE-RSA-AES128-SHA:@SECLEVEL=0"


class Machine:
    def __init__(self, kind, ciphers=OLD, tls=ssl.TLSVersion.TLSv1_2):
        self.kind, self.did, self.ciphers, self.tls = kind, DIDS[kind], ciphers, tls
        self.ca = self.certificate = self.key = None
        self.told, self.client = [], None
        self.loop = asyncio.get_running_loop()
        self.news = asyncio.Event()

    def context(self, ca=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.set_ciphers(self.ciphers)
        context.options &= ~(ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1)
        context.minimum_version = context.maximum_version = self.tls
        if ca is None:  # the first request: any certificate will do
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        else:
            context.load_verify_locations(cadata=ca)
            with tempfile.NamedTemporaryFile() as file:
                file.write(self.key + self.certificate.encode())
                file.flush()
                context.load_cert_chain(file.name)
        return context

    host = "common.lgthinq.com"

    async def ask(self, session, port, method, path, context, **more):
        # Every name leads to this computer, as the DNS records will do. The name is still sent and checked.
        headers = {"x-service-code": "SVC202", "x-model-name": MODELS[self.kind], "Host": self.host}
        async with session.request(
            method, f"https://127.0.0.1:{port}{path}", ssl=context, server_hostname=self.host, headers=headers, **more
        ) as answer:
            data = await answer.json()
            assert data["resultCode"] == "0000"
            return data["result"]

    async def enroll(self, port):
        self.pem_key()
        async with aiohttp.ClientSession() as session:
            servers = await self.ask(session, port, "GET", "/route", self.context())
            assert await self.ask(session, port, "GET", "/route/certificate", self.context()) == ["common-server", "aws-iot"]
            self.ca = (await self.ask(session, port, "GET", "/route/certificate?name=common-server", self.context()))["certificatePem"]
            # From here on it checks the certificate, against the CA it was given
            checked = self.context()
            checked.check_hostname, checked.verify_mode = True, ssl.CERT_REQUIRED
            checked.load_verify_locations(cadata=self.ca)
            body = json.dumps({"otp": "0123", "csr": self.request.decode()})
            signed = await self.ask(session, port, "POST", f"/device/{self.did}/certificate", checked, data=body)
            self.certificate = signed["certificatePem"]
            assert (await self.ask(session, port, "GET", "/route/certificate?name=aws-iot", checked))["certificatePem"] == self.ca
        return servers

    async def trust_again(self, port, host="aic-common.lgthinq.com"):
        """What a machine does that LG has set up, when it restarts. It keeps the certificate it has from LG."""
        self.host = host
        if self.key is None:
            self.pem_key()
            authority = new_authority()  # stands for LG's
            self.certificate = sign_request(authority, self.request.decode())
        async with aiohttp.ClientSession() as session:
            servers = await self.ask(session, port, "GET", "/route", self.context())
            self.ca = (await self.ask(session, port, "GET", "/route/certificate?name=aws-iot", self.context()))["certificatePem"]
        return servers

    def pem_key(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "*.clip.com"), x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LGE")])
        self.request = (
            x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
        )

    async def connect(self, port, server="laundry.lan", did=None, protocol=paho.MQTTv31):
        """Connect as MQTT 3.1 with the 36-character id, checking the server's name and CA."""
        client = self.client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=did or self.did, protocol=protocol)
        context = self.context(self.ca)

        class Named(ssl.SSLContext):
            pass

        real = context.wrap_socket
        context.check_hostname = True
        client.tls_set_context(context)
        # paho checks the name it connects to, which is an address here
        client._ssl_wrap_socket = lambda sock: real(sock, server_hostname=server)
        connected = asyncio.Event()
        self.refused = None

        def on_connect(_c, _u, _f, reason, _p):
            self.refused = reason.is_failure
            if not reason.is_failure:
                client.subscribe(f"lime/devices/{self.did}", 1)
            self.loop.call_soon_threadsafe(connected.set)

        def on_message(_c, _u, message):
            self.told.append(json.loads(message.payload))
            self.loop.call_soon_threadsafe(self.news.set)

        client.on_connect, client.on_message = on_connect, on_message
        client.reconnect_delay_set(60, 60)
        await self.loop.run_in_executor(None, lambda: client.connect("127.0.0.1", port, 60))
        client.loop_start()
        await asyncio.wait_for(connected.wait(), 5)

    def say(self, cmd, data=None, did=None):
        did = did or self.did
        payload = {"mid": 1, "did": did, "kind": MODELS[self.kind], "cmd": cmd, "rssi": -60, "data": data, "type": 1}
        self.client.publish(getattr(self, "topic", "clip/message/devices/" + self.did).replace(self.did, did), json.dumps(payload).encode() + b"\0", qos=1)

    async def hears(self, cmd, timeout=8):
        async with asyncio.timeout(timeout):
            while True:
                for index, message in enumerate(self.told):
                    if message["cmd"] == cmd:
                        return self.told.pop(index)
                self.news.clear()
                await self.news.wait()

    async def register(self, step="deploy", model=None, lg=False):
        info = {"modelName": MODELS[self.kind], "modemType": "RTK_RTL8711am", "appVersion": "clip_hna_v2.9.244"}
        payload = {"mid": 1, "did": self.did, "kind": model or MODELS[self.kind], "cmd": step, "data": {"appInfo": info}, "type": 0}
        before = "$aws/rules/clip_provisioning_rule/" if lg else ""
        self.client.publish(f"{before}clip/provisioning/devices/{self.did}", json.dumps(payload).encode() + b"\0", qos=1)
        answer = await self.hears("completeProvisioning")
        assert answer["did"] == self.did and answer["data"]["provisioningType"] == step
        topics = answer["data"]["appInfo"]["publication"]
        assert topics["provisioning"] == f"{before}clip/provisioning/devices/{self.did}"
        self.topic = topics["message"]
        lg_topic = f"$aws/rules/clip_http_action_rule/clip/devices/{self.did}/message"
        assert self.topic == (lg_topic if lg else f"clip/message/devices/{self.did}")
        self.say("completeProvisioning_ack")

    def show(self, name):
        self.say("device_packet", FRAMES[self.kind][name].upper())

    async def clock(self):
        self.say("req_timesync")
        return base64.b64decode((await self.hears("resp_timesync"))["data"])

    async def leave(self, politely=True):
        if self.client is not None:
            client, self.client = self.client, None
            if politely:
                client.disconnect()
            else:
                client._sock_close()
            await self.loop.run_in_executor(None, client.loop_stop)
