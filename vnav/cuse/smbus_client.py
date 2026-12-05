import errno
import sys

from smbus2 import SMBus

with SMBus(sys.argv[1]) as bus:
    print("present 0x48 reg 0x0f:", hex(bus.read_byte_data(0x48, 0x0F)))
    bus.write_byte_data(0x48, 0x20, 0x77)
    print("write/read back 0x20:", hex(bus.read_byte_data(0x48, 0x20)))
    print("read_word_data 0x10:", hex(bus.read_word_data(0x48, 0x10)))
    try:
        bus.read_byte_data(0x49, 0)
        print("absent 0x49: NO ERROR (unexpected)")
    except OSError as e:
        print("absent 0x49: OSError errno=%d (%s) EREMOTEIO=%s" % (e.errno, errno.errorcode[e.errno], e.errno == errno.EREMOTEIO))
