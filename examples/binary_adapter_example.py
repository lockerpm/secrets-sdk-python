from locker.binary_adapter import BinaryAdapter


if __name__ == '__main__':
    access_key = "my_access_key"
    api_base = "https://api.locker.io"
    api_version = None
    binary_adapter = BinaryAdapter(
        access_key=access_key, api_base=api_base, api_version=api_version
    )
    cli = "height 12"
    output_data = binary_adapter.call(
        cli, asjson=False
    )
    print(output_data)
