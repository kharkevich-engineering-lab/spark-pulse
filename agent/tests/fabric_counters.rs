//! Each RoCE port's byte counters, read from a sysfs tree of our own.

use std::fs;
use std::path::Path;

use spark_pulse_agent::facts::fabric_stats;

#[test]
fn fabric_counters_are_bytes_and_absent_when_unread() {
    let root = std::env::temp_dir().join(format!("sp-fabric-{}", std::process::id()));
    let _ = fs::remove_dir_all(&root);
    let put = |path: &str, text: &str| {
        let path = root.join(path);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    };
    fs::create_dir_all(root.join("infiniband/rocep1s0f1/device/net/enp1s0f1np1")).unwrap();
    put("infiniband/rocep1s0f1/ports/1/state", "4: ACTIVE\n");
    put(
        "infiniband/rocep1s0f1/ports/1/counters/port_xmit_data",
        "1000\n",
    );
    put(
        "infiniband/rocep1s0f1/ports/1/counters/port_rcv_data",
        "0\n",
    );
    put("net/enp1s0f1np1/speed", "200000\n");
    put("net/enp1s0f1np1/statistics/tx_bytes", "7\n");
    // A port with no link: `-1` is no speed, and it has no counters here.
    fs::create_dir_all(root.join("infiniband/rocep1s0f0/device/net/enp1s0f0np0")).unwrap();
    put("infiniband/rocep1s0f0/ports/1/state", "1: DOWN\n");
    put("net/enp1s0f0np0/speed", "-1\n");

    put("uptime", "12345.67 54321.00\n");

    let read = fabric_stats(&root, &root.join("uptime"));
    let _ = fs::remove_dir_all(&root);
    let [down, up] = read.ports.as_slice() else {
        panic!("two ports, by name: {read:?}");
    };
    assert_eq!(
        (up.hca.as_str(), up.netdev.as_str()),
        ("rocep1s0f1", "enp1s0f1np1")
    );
    assert!(up.is_up && !down.is_up);
    assert_eq!(read.uptime_ms, 12_345_670);
    // The HCA counts 4-byte words.
    assert_eq!((up.rdma_tx_bytes, up.rdma_rx_bytes), (Some(4000), Some(0)));
    assert_eq!((up.net_tx_bytes, up.net_rx_bytes), (Some(7), None));
    assert_eq!((up.speed_mbps, down.speed_mbps), (Some(200_000), None));
    assert_eq!(down.rdma_tx_bytes, None);
    assert!(
        fabric_stats(Path::new("/nonexistent"), Path::new("/nonexistent"))
            .ports
            .is_empty()
    );
}
