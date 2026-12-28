// Tells a ThinQ2 machine in Wi-Fi setup mode which Wi-Fi to join. After that it asks common.lgthinq.com where its server is.
// Based on rethink-setup.ts of anszom/rethink (GPL-2.0) and its pull request 131, which these models needed elsewhere: send the
// Wi-Fi twice, the second time with what the machine's own scan found, and wait before letting it go.
// The Wi-Fi password comes in through stdin and is never printed.
//   <password on stdin> | node provision.mjs --ssid NAME [--host 192.168.120.254] [--local IP] [--port 5500] [--info]
import tls from 'node:tls'
import { constants as c } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { setTimeout as sleep } from 'node:timers/promises'

const args = process.argv.slice(2)
const arg = (name, fallback) => (args.includes(name) ? args[args.indexOf(name) + 1] : fallback)
const infoOnly = args.includes('--info')
const ssid = arg('--ssid')
const host = arg('--host', '192.168.120.254')
const port = Number(arg('--port', 5500))
const releaseDelay = Number(arg('--release-delay', 4000))
const password = infoOnly ? '' : readFileSync(0, 'utf8').replace(/\r?\n$/, '')
if (!infoOnly && (!ssid || password.length < 8)) {
  console.error('needs --ssid, and a Wi-Fi password of at least 8 characters on stdin')
  process.exit(2)
}
const b64 = (s) => Buffer.from(s, 'utf8').toString('base64')

const publicKey = `-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEApYRAZXRWijMuWNr9LHOJ
fcPcZHDYcO3CwRF9olsPvtJpkrDXR7jEDA6qPHF1jvJ7ArxDLVj8rbkwXb3oXNmN
Sc+n0DPNDiRgghDaDyJpN0qfzmt06MKdihVScwghyYKWD+oA9d1+j3wy3W32he+X
7FnS+yUmmbQ8cT0PYS7p2E8YtbgHrH+SbUzHAgBbaS8E92l7f0qOpQFmYEyP/OX+
1n0dLdXXJ8kFxCLP2n8Wy6XXTutrT0YuZCxabPVYSKsjLh86MuHEM6V8BdBoZItW
qA1bDeDvjP7QC93lGxmwIYR0H8VVQq7gBZYWpPfsRSfwsE/PCMrF1WS4sPnSauaV
QwIDAQAB
-----END PUBLIC KEY-----
`

// What the machine answers, without anything secret or identifying
const HIDE = /pass|encrypt|cert|otp|key|token|uuid|mac|serial|did/i
const show = (v, k = '') => {
  if (v && typeof v === 'object') return Array.isArray(v) ? v.map((x) => show(x, k)) : Object.fromEntries(Object.entries(v).map(([a, b]) => [a, show(b, a)]))
  if (typeof v !== 'string') return v
  if (HIDE.test(k)) return v ? '[hidden]' : '[empty]'
  return password && (v.includes(password) || v.includes(b64(password))) ? '[hidden]' : v
}

// JSON objects follow each other without a separator
function splitter(onMessage) {
  let buf = ''
  return (chunk) => {
    buf += chunk
    for (;;) {
      const start = buf.indexOf('{')
      if (start < 0) return
      let depth = 0, str = false, esc = false, end = -1
      for (let i = start; i < buf.length; i++) {
        const ch = buf[i]
        if (str) { if (esc) esc = false; else if (ch === '\\') esc = true; else if (ch === '"') str = false; continue }
        if (ch === '"') str = true
        else if (ch === '{') depth++
        else if (ch === '}' && --depth === 0) { end = i; break }
      }
      if (end < 0) return
      onMessage(JSON.parse(buf.slice(start, end + 1)))
      buf = buf.slice(end + 1)
    }
  }
}

const connect = () => new Promise((resolve, reject) => {
  const s = tls.connect({
    host, port, localAddress: arg('--local'), rejectUnauthorized: false, minVersion: 'TLSv1', ciphers: 'ALL:@SECLEVEL=0',
    sigalgs: 'RSA+SHA256:RSA+SHA384:RSA+SHA512:RSA-PSS+SHA256:ECDSA+SHA256:RSA+SHA1:ECDSA+SHA1',
    secureOptions: c.SSL_OP_ALLOW_UNSAFE_LEGACY_RENEGOTIATION | c.SSL_OP_LEGACY_SERVER_CONNECT,
  }, () => { s.setTimeout(0); resolve(s) })
  s.setTimeout(6000, () => s.destroy(new Error('no answer')))
  s.once('error', reject)
})

let socket
for (let i = 1; ; i++) {
  try { socket = await connect(); break } catch (e) {
    if (i === 8) { console.error(`can't reach the machine at ${host}:${port}: ${e.message}`); process.exit(3) }
    await sleep(2000)
  }
}
console.log(`connected to the machine (${socket.getProtocol()}, ${socket.getCipher().name})`)

const waiting = []
let failed
const fail = (e) => { failed = e; while (waiting.length) waiting.shift().reject(e) }
socket.setEncoding('utf8')
socket.on('data', splitter((m) => { if (m.type === 'response') waiting.shift()?.resolve(m) }))
socket.on('error', fail)
socket.on('close', () => fail(new Error('the machine closed the connection')))

function request(cmd, data) {
  if (failed) return Promise.reject(failed)
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error(`${cmd}: no answer in 30 seconds`)), 30_000)
    waiting.push({
      resolve: (m) => {
        clearTimeout(t)
        console.log(`${cmd}:`, JSON.stringify(show(m.data ?? {})))
        const r = m.data?.result
        if (r && r !== '000') reject(new Error(`${cmd}: the machine answered error ${r}`))
        else resolve(m.data ?? {})
      },
      reject: (e) => { clearTimeout(t); reject(e) },
    })
    socket.write(JSON.stringify({ type: 'request', cmd, data }) + '\n')
  })
}

try {
  const Y = { constantConnect: 'Y' }
  if (!infoOnly) await request('setDeviceInit', { set: 'true', ...Y })
  const info = await request('getDeviceInfo', { subCountryCode: 'DE', regionalCode: 'eic', timezone: '+0100', publicKey, ...Y })
  console.log(`MACHINE model=${info.modelName} type=${info.deviceType} protocol=${info.protocolVer} module=${info.demandType ?? info.modemType} firmware=${info.modemVer ?? info.softVer}`)
  if (infoOnly) { socket.destroy(); process.exit(0) }
  const only = arg('--only-model')
  if (only && info.modelName !== only) throw new Error(`this is ${info.modelName}, not ${only}: nothing sent`)

  await request('setCertInfo', { otp: '0123456789abcdef0123456789abcdef0123456789abcdef', svccode: 'SVC202', svcphase: 'OP', ...Y })
  const wifi = { format: 'B64', ssid: b64(ssid), password: b64(password), security: 'WPA2_PSK', cipher: 'AES', ...Y }
  const home = (await request('setApInfo', wifi)).homeNetwork
  if (home && typeof home === 'object') {
    const more = {}
    if (home.freq != null) more.frequency = Number(home.freq) || home.freq
    if (home.security) more.security = home.security
    if (home.encryption) more.cipher = home.encryption
    await request('setApInfo', { ...wifi, ...more })
  }
  await sleep(releaseDelay)
  // Some machines drop the connection instead of answering this one
  await request('releaseDev', Y).catch((e) => { if (!/closed|ECONNRESET|no answer/.test(e.message)) throw e })
  await sleep(1500)
  console.log(`DONE the machine is leaving setup mode and joining ${ssid}`)
  socket.destroy()
  process.exit(0)
} catch (e) {
  console.error('FAILED', e.message)
  socket.destroy()
  process.exit(4)
}
