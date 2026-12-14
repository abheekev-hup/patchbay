# Patchbay
Patchbay is a Windows desktop application for routing audio from individual applications to specific playback devices. It acts as a per-app audio control panel, allowing users to send each program to different speakers, headphones, DACs, or virtual audio outputs.
## Core Features
- **Per-application routing:** Assign individual programs, such as browsers, games, music players, and editing tools, to separate audio endpoints.
- **Persistent routes:** Saved routes are reapplied automatically when applications reopen or output devices reconnect.
- **Live audio monitoring:** Active applications, playback status, selected endpoints, and real-time VU meters are displayed in a compact desktop interface.
- **Device overview:** Shows the Windows default output and lists the applications routed to each available device.
- **System integration:** Uses Windows Core Audio and audio-policy APIs to change routes without requiring applications to modify their own settings.
- **Dark desktop interface:** Built with PySide6 using a focused broadcast-console design.
## Audio Enhancement
Patchbay can process routed audio through a virtual cable before sending it to a real playback device. Supported enhancements include:
- Eight-band parametric equalizer
- Bass and clarity controls
- Stereo surround-width processing
- Loudness gain
- Soft limiting to prevent clipping
- Music, Movie, Voice, Bass+, and Flat presets
- Live frequency-response visualization
- Direct bypass comparison
- Automatic stream recovery when devices disconnect or reconnect
## Example Workflows
- Send YouTube Music to external speakers while keeping calls on headphones.
- Route a game to a USB DAC and system alerts to the default output.
- Send video-editing software through Patchbay's enhancer for clearer previews.
- Keep background application audio separate from voice, meeting, or communication tools.
## Requirements
- Windows 10 build 1803 or newer
- Windows 11
- Python 3.10 or newer
- WASAPI-compatible audio devices
- VB-Audio Virtual Cable or another compatible virtual cable for enhancement mode
## Technology
Patchbay uses PySide6 for the interface, PyCaw and COMTypes for Windows audio integration, Psutil for process detection, NumPy and SciPy for DSP, and Sounddevice for WASAPI streaming.
## How to run?
- pip install -r requirements.txt
- python patchbay.py
Run this code on your computer terminal.
