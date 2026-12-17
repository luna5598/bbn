"""Beijing calendar for alerts and daily quotas. Exchange timestamps stay in ms."""
from datetime import datetime
from zoneinfo import ZoneInfo

from fetch_market import H

ZONE = ZoneInfo("Asia/Shanghai")
DAY = 24*H
OFFSET = 8*H


def day_number(at):
    return (at+OFFSET)//DAY


def day_start(number):
    return number*DAY-OFFSET


def midnight(at):
    return day_start(day_number(at))


def stamp(at, *, seconds=False):
    return datetime.fromtimestamp(at/1000, ZONE).strftime("%m-%d %H:%M:%S" if seconds else "%m-%d %H:%M")
