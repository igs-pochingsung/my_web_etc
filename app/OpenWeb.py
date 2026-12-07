import webbrowser
from Tools.ListChooser import ListChooser

# report: True 的目標才開放 SifuLink 頁的連線通報按鈕
IP_MAP = {
    "Client - ICE": {"ip": "192.168.121.37"},
    "Client - JANE": {"ip": "192.168.121.192"},
    # "Client - LEAVI": {"ip": "192.168.121.115"},
    "Client - DING": {"ip": "192.168.121.74"},
    "Client - C JER": {"ip": "192.168.121.150"},
    # "Client - GOUWEI": {"ip": "192.168.123.121"},
    # "Client - PAULO": {"ip": "192.168.121.108"},
    # "Client - KIDD": {"ip": "192.168.132.71"},
    "Client - 56": {"ip": "192.168.121.56"},
    "Both - STEVELEE": {"ip": "192.168.121.48", "report": True},
    "SERVER - POC": {"ip": "192.168.121.86", "report": True},
    # "SERVER - KUO": {"ip": "192.168.121.139"},
    # "SERVER - SIMONWEI": {"ip": "192.168.132.70"},
    "PAN": {"ip": "192.168.121.45"},
    "DEV - 50": {"ip": "192.168.121.50", "report": True},
    "DEV - 142": {"ip": "192.168.121.142", "report": True},
    "DEV - 176(5.24)": {"ip": "192.168.5.24", "report": True},
    "DEV - Cross(macross-dev)": {"ip": "35.198.231.50"},
}
GAME_LIST = ["ZombieAwaken", "MrFortune", "MoneyTree", "LuckyBuddha", "BlizzardDragon", "AladdinAdventure", "Circus", "OceanParadise"]
URL = "http://{client_ip}:{client_port}/?devAccount={account}&currency=Coin&site=,http://{server_ip}:8080,,http://{server_ip}:18080,http://{server_ip}:9410&game={game}&InternalMode=true&lang={lang}"


def _local_mode():
    sorted_ip_key_list = sorted(IP_MAP.keys())
    sorted_ip_list = [IP_MAP[key]["ip"] for key in sorted_ip_key_list]
    ipl = ListChooser(sorted_ip_list, sorted_ip_key_list, "Choose CLIENT IP")
    client_ip = ipl.choose()
    client_port = raw_input("Input client port[7457]: ")
    if not client_port:
        client_port = 7457
    ipl.pre_show = "Choose SERVER IP"
    server_ip = ipl.choose()
    gl = ListChooser(GAME_LIST, pre_show="Choose Game")
    game = gl.choose()
    account = raw_input("Input account[poc0001]: ")
    if not account:
        account = "poc0001"

    url = URL.format(client_ip=client_ip, client_port=client_port, server_ip=server_ip, account=account, game=game)
    print (
        "client_ip: {}, client_port: {}, server_ip: {}, game: {}, account: {}".format(client_ip, client_port, server_ip,
                                                                                      game, account))
    print ("url: {}".format(url))

    webbrowser.open(url)


def getIpOption():
    return sorted(IP_MAP.keys())


def getIpFromOption(option):
    return IP_MAP[option]["ip"]


def getReportIpOptions():
    """有開放連線通報的目標名稱清單"""
    return sorted(k for k, v in IP_MAP.items() if v.get("report"))


def getUrl(client_ip, client_port, server_ip, account, game, lang):
    return URL.format(client_ip=client_ip, client_port=client_port, server_ip=server_ip, account=account, game=game, lang=lang)


def _web_mode():
    pass


if __name__ == "__main__":
    if raw_input("Input W to run Web mode[default Local Mode]: ").upper() == "W":
        _web_mode()
    else:
        _local_mode()
