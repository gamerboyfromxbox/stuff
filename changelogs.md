CODEROT: DEAD SIGNAL - game + multiplayer server

1. Put server.py and index.html in the same folder.
2. Run:        python3 server.py
3. Open        http://<your-computer's-IP>:8000   on every device (PC, phone, Xbox browser, Quest browser).
   Multiplayer -> create a room on one device, tap it in the room list on the others, host presses START MATCH.

VR (Quest / WebXR) needs HTTPS. Make a certificate once, then run with it:
   openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 365 -subj "/CN=coderot"
   python3 server.py --cert cert.pem --key key.pem
   then open  https://<your-computer's-IP>:8000  and accept the certificate warning.

Tips: set up the room on a flat screen first, then press ENTER VR once the match starts.
Single-player, the jet mission and the What's New page work without the server (just open index.html).
