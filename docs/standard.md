# SDK Standard

## 1. Package name

`locker`

Example:

```
import locker
```

```
const locker = require('locker')
```

## 2. Entities name

- Environment
- Secret
- AccessKey
- BaseAPI


## 3. Usage

- Set base api, access key

```
import locker

locker.base_api = "https://api.locker.io"
locker.access_key = "your_access_key"

```

- CRUD Methods
  - list
  - get
  - create
  - update
  - delete


- CRUD Secret: 2 options:

**Quick**

```
secrets = locker.list()

secret = locker.get("GOOGLE_API_KEY")

secret = locker.create("FIREBASE_API_KEY", "firebase_secret")

secret = locker.update("FIREBASE_API_KEY", "new_firebase_secret")

locker.delete("FIREBASE_API_KEY")
```

**Standard**

```
secrets = locker.Secret.list()

secret = locker.Secret.get("GOOGLE_API_KEY")

secret = locker.Secret.create("FIREBASE_API_KEY", "firebase_secret")

secret = locker.Secret.update("FIREBASE_API_KEY", "new_firebase_secret")

locker.Secret.delete("FIREBASE_API_KEY")

```

- CRUD Environment

```
secrets = locker.Environment.list()

secret = locker.Environment.get(id)

secret = locker.Environment.create(data)

secret = locker.Environment.update(data)

locker.Secret.Environment(id)

```
