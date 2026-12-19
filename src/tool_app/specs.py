"""5 个工具应用的桌面壳配置。"""

TOOL_SPECS = {
    "EasyCounter": {
        "title": "易计票",
        "static": "easycounter",
        "console_tab": "counter",
        "single_instance": "EasyClassEasyCounter",
        "window": {"width": 1280, "height": 800, "min_width": 960, "min_height": 640},
        "capabilities": ["notify", "fileDialog", "account", "window", "localLists"],
        "has_assets": True,
        "has_local_lists": True,
    },
    "EasyTasks": {
        "title": "易任务",
        "static": "easytasks",
        "console_tab": "tasks",
        "single_instance": "EasyClassEasyTasks",
        "window": {"width": 1280, "height": 800, "min_width": 960, "min_height": 640},
        "capabilities": ["notify", "fileDialog", "account", "window", "localLists"],
        "has_assets": False,
        "has_local_lists": True,
    },
    "EasySeats": {
        "title": "易排座",
        "static": "easyseats",
        "console_tab": "seats",
        "single_instance": "EasyClassEasySeats",
        "window": {"width": 1360, "height": 860, "min_width": 960, "min_height": 640},
        "capabilities": ["notify", "fileDialog", "account", "window", "localLists"],
        "has_assets": False,
        "has_local_lists": True,
    },
    "EasyScore": {
        "title": "易积分",
        "static": "easyscore",
        "console_tab": "score",
        "single_instance": "EasyClassEasyScore",
        "window": {"width": 1280, "height": 800, "min_width": 960, "min_height": 640},
        "capabilities": ["notify", "fileDialog", "account", "window", "localLists"],
        "has_assets": False,
        "has_local_lists": True,
    },
    "EasyTextCounter": {
        "title": "易字数",
        "static": "easytextcounter",
        "console_tab": "",
        "single_instance": "EasyClassEasyTextCounter",
        "window": {"width": 1200, "height": 820, "min_width": 960, "min_height": 640},
        "capabilities": ["notify", "fileDialog", "account", "window"],
        "has_assets": False,
        "has_local_lists": False,
    },
}

WS_SUBPATHS = ("counter/ws", "tasks/ws", "score/ws", "seat-charts/ws")
