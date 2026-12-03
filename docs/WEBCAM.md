# Webcam

The browser camera reaches Linux apps as a normal V4L2 webcam:

```text
browser getUserMedia -> MediaRecorder (WebM) -> WS /video/cam (or /u/<user>/video/cam)
  -> yourdaas-agent (computer :7073) -> ffmpeg -> /dev/video0 (v4l2loopback)
```

The container cannot create the virtual camera by itself: the host must
provide a v4l2loopback device and the control plane must pass it into the
user's container.

Host setup (once):

```bash
sudo apt install v4l2loopback-dkms   # if the module is missing
sudo modprobe v4l2loopback devices=1 video_nr=10 card_label=YourDaaS exclusive_caps=1
```

Then set `WEBCAM_DEVICE=/dev/video10` in `.env` and recreate the user's
container (Repair after removing the old one, or a factory reset). New
containers get `/dev/video10` mapped to `/dev/video0` inside, and the
desktop user joins the `video` group (gid 44 on Debian hosts) so it can
write to it. If the host device has another owning group, adjust its
permissions (udev rule) or the bridge closes with 4403.

Without the device, the Webcam button reports "no virtual camera" and the
bridge closes the socket (4404) instead of faking a feed. One loopback
device serves one desktop at a time; give each concurrent desktop its own
`video_nr` and matching `WEBCAM_DEVICE` per deployment.
