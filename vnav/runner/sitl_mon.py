# Connects to SITL MAVLink (TCP 5830), logs ATTITUDE and SIMSTATE to a CSV until killed
import sys, time
from pymavlink import mavutil
m = mavutil.mavlink_connection("tcp:127.0.0.1:5830")
out = open(sys.argv[1], "w"); out.write("t,type,a,b,c\n")
m.mav.request_data_stream_send(1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
while True:
    msg = m.recv_match(type=["ATTITUDE", "SIMSTATE", "HEARTBEAT"], blocking=True, timeout=5)
    if msg is None: continue
    t = time.time()
    if msg.get_type() == "ATTITUDE": out.write(f"{t},ATT,{msg.roll},{msg.pitch},{msg.yaw}\n")
    elif msg.get_type() == "SIMSTATE": out.write(f"{t},SIM,{msg.roll},{msg.pitch},{msg.yaw}\n")
    else: out.write(f"{t},HB,{msg.base_mode},{msg.custom_mode},0\n")
    out.flush()
