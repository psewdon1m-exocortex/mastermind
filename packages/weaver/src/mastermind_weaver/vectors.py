"""Binary encoding shared by the index and its embedding provider."""
import struct

VECTOR = struct.Struct("<384f")
