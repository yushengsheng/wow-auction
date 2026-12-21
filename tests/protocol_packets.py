"""Decode bounded transport packets for synthetic peers and logical assertions."""
import zlib


class BulkPeer:
    def __init__(self):
        self.stage = None

    def accept(self, wire):
        fields = wire.split("|")
        operation = fields[2]
        if not operation.startswith("BULK"):
            return wire
        assert len(wire) <= 8192 and wire.isascii()
        if operation == "BULKBEGIN":
            assert self.stage is None
            self.stage = dict(id=fields[3], header=bytes.fromhex(fields[7]).decode("ascii"), chunks=[])
        elif operation == "BULKPART":
            assert self.stage and fields[3] == self.stage["id"]
            assert int(fields[4]) == len(self.stage["chunks"]) + 1
            self.stage["chunks"].append(bytes.fromhex(fields[5]).decode("ascii"))
        elif operation == "BULKCOMMIT":
            stage = self.stage
            assert stage and fields[3] == stage["id"] and int(fields[4]) == len(stage["chunks"])
            records = "".join(stage["chunks"])
            assert int(fields[5]) == (len(records.split(";")) if records else 0)
            assert fields[6] == f"{zlib.adler32(records.encode('ascii')) & 0xffffffff:08x}"
            header = stage["header"].split("|")
            assert header[1] == fields[1]
            header[{"CONFIG": 5, "RECOVER": 21, "GUARDIANRESTORE": 22}[header[2]]] = records
            self.stage = None
            return "|".join(header)
        elif operation == "BULKABORT":
            if self.stage and self.stage["id"] == fields[3]:
                self.stage = None
        else:
            raise AssertionError("Unknown bulk packet")
        return None


def logical_wires(packets):
    peer = BulkPeer()
    return [wire for packet in packets if (wire := peer.accept(packet)) is not None]


def logical_operations(packets):
    return [wire.split("|")[2] for wire in logical_wires(packets)]
