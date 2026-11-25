# fake `awg`: keeps peers in a JSON file passed as the first argument
import json, sys, pathlib
state = pathlib.Path(sys.argv[1]); args = sys.argv[2:]
peers = json.loads(state.read_text()) if state.exists() else {}
if args[:1] == ["show"]:
    print("\t".join(["priv", "pub", "51820", "off"]))
    for k, v in sorted(peers.items()):
        print("\t".join([k, v["psk"], "(none)", v["ips"], "0", "0", "0", "off"]))
    sys.exit(0)
if args[:1] == ["set"]:
    key = args[args.index("peer") + 1]
    if "remove" in args:
        peers.pop(key, None)
    else:
        psk = pathlib.Path(args[args.index("preshared-key") + 1]).read_text().strip()
        peers[key] = {"psk": psk, "ips": args[args.index("allowed-ips") + 1]}
    state.write_text(json.dumps(peers)); sys.exit(0)
sys.exit(2)
