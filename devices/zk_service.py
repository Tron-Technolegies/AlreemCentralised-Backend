from zk import ZK


def verify_zk_device(ip_address, port, expected_serial, password=0):
    client = ZK(
        str(ip_address),
        port=port,
        timeout=10,
        password=password,
        force_udp=False,
    )
    connection = client.connect()

    try:
        actual_serial = str(connection.get_serialnumber() or "").strip()
        if actual_serial != expected_serial:
            raise ValueError(
                f"Serial mismatch. Expected {expected_serial}, "
                f"device returned {actual_serial or '(empty)'}."
            )
        return actual_serial
    finally:
        connection.disconnect()