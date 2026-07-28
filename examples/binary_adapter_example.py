from dotenv import load_dotenv

from locker import Locker

load_dotenv()
locker = Locker.from_env()
capabilities = locker.capabilities()

print("Connected to Locker CLI", capabilities["cli"]["version"])
