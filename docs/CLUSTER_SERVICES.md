# Cluster Services Reference

## security-agent

The **security-agent** (`ansible/roles/security_agent/`) is a lightweight log anomaly detection and alert-signing service running on the cluster.

- **Log ingestion:** Listens for incoming log streams on TCP port `9000` (`TCP_LISTEN_PORT`) and connects to the cluster MQTT broker (`mqtt.service.consul:1883`, with optional TLS client certificates from `/etc/nomad.d/tls/`).
- **Anomaly detection:** Tracks log volume over time windows using PyOD's Isolation Forest (`IForest`) model (`pyod`, `numpy`, `scikit-learn`, `scipy`) to detect anomalous spikes or drops.
- **Cryptographic alert signing:** Deterministically signs alert payloads with an ECDSA `SECP256R1` private key (`cryptography` library, configured via `ATPROTO_PRIVATE_KEY_HEX` and `ATPROTO_DID`, defaulting to `did:plc:security_agent`).
