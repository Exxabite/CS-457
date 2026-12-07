1. CLI Argument Parsing & Usage Guidance
Client correctly implements -h (help), -i <server_hostname_or_ip> (required), and -p <port> (required). Server correctly implements -h (help) and -p <port> (required) and binds listening socket to 0.0.0.0. Validates port numbers (range 1024-65535) and displays helpful usage syntax when arguments are missing or malformed. 

2. Client Code Support for DNS Hostname Resolution
Client source code supports resolving hostnames via DNS (e.g., socket.gethostbyname(), socket.getaddrinfo(), or passing the hostname to socket.connect()) rather than hardcoding an IP address, and catches socket.gaierror cleanly if an unresolvable hostname is passed. (Note: Only code-level support for DNS resolution is checked in Sprint 3, such as testing with localhost; live Cisco router DNS resolution is configured and verified in Sprint 4). 

3. TCP Socket Stream Framing & Message Serialization
Correctly initializes TCP stream sockets (AF_INET, SOCK_STREAM). Strictly implements the wire framing mechanism specified in Sprint 1 (e.g., newline delimiters or 4-byte length prefix) to reliably delineate application message boundaries across TCP chunks. Serializes and deserializes structured payloads cleanly on both client and server sides.

4. Server Concurrency & Multiplayer FSM Realization
Server fully realizes the concurrency architecture designed in Sprint 2 (multi-threading with worker threads OR non-blocking multiplexing with selectors). Accepts two simultaneous client connections, isolates game session state, enforces turn progression according to the Sprint 1 FSM, and broadcasts state updates cleanly to both players. 

5. Code Quality, Interactive Execution Log & Git Delivery
Source code is modular, well-commented, and adheres to clean coding practices (PEP 8 for Python). Submits an intermediate execution log or console screenshot demonstrating a working multi-turn game session between two clients and the server (tested locally on localhost / 127.0.0.1). All code is committed and pushed to Git. 