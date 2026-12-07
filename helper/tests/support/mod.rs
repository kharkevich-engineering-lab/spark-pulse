//! Test-only signing for the composite trust chain (#349): fixed, public,
//! worthless keys whose seeds are hashes of a label, derived exactly as
//! `scripts/helper-trust.py` derives them, so a Rust-signed message and a
//! pyca-signed one come from the same keys.
#![allow(dead_code)]

use ed25519_dalek::{Signer, SigningKey};
use ml_dsa::{ExpandedSigningKey, Keypair, MlDsa65, Seed, SigningKey as PqSigningKey};
use sha2::{Digest, Sha256};
use spark_pulse_helper::trust::{self, Key};

pub struct TestKey {
    ed: SigningKey,
    pq_seed: [u8; 32],
}

pub fn key(label: &str) -> TestKey {
    let ed: [u8; 32] = Sha256::digest(format!("spark-pulse-test-{label}")).into();
    let pq_seed: [u8; 32] = Sha256::digest(format!("spark-pulse-test-pq-{label}")).into();
    TestKey {
        ed: SigningKey::from_bytes(&ed),
        pq_seed,
    }
}

impl TestKey {
    pub fn public(&self) -> Key {
        let pq = PqSigningKey::<MlDsa65>::from_seed(&Seed::from(self.pq_seed));
        let encoded = pq.verifying_key().encode();
        let mut bytes = self.ed.verifying_key().to_bytes().to_vec();
        bytes.extend_from_slice(encoded.as_slice());
        Key::from_bytes(&bytes).expect("a composite key has a fixed length")
    }

    /// Both halves, under `context`.
    pub fn sign(&self, context: &[u8], message: &[u8]) -> Vec<u8> {
        let mut out = self.sign_ed25519(context, message);
        out.extend_from_slice(&self.sign_ml_dsa(context, message));
        out
    }

    pub fn sign_ed25519(&self, context: &[u8], message: &[u8]) -> Vec<u8> {
        self.ed
            .sign(&trust::ed25519_input(context, message))
            .to_bytes()
            .to_vec()
    }

    pub fn sign_ml_dsa(&self, context: &[u8], message: &[u8]) -> Vec<u8> {
        let sk = ExpandedSigningKey::<MlDsa65>::from_seed(&Seed::from(self.pq_seed));
        sk.sign_deterministic(message, context)
            .expect("the context is short")
            .encode()
            .as_slice()
            .to_vec()
    }
}
