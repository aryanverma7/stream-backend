"""
The banner words' shapes for game_ocr: event -> (its box in a 320x103 frame, the word inside that box as
a 1-bit image, zlib + base64). Each was cut from one real frame, cropped as the PC agent does by default.
"""
SHAPES = {
    "wasted": ((78, 25, 242, 68),
        "eNrF0s0NwyAMBWBXHDgyAqNktHSDzNRNWnUBqhxKVMKr7ZDm95BKlYreAX0ywkYQ/XidcP4v+lBfYBA4LhIhEgo6JEkki2wVcYNH"
        "5tRAAy4oWIFTsFkgZhhxP4aOMe9jC45gRNMxdmgzGVSBfCK3QW5+xH6B/YjP7OSiJGVQtIzJ60QrrNYIYEDM8aXoD6Odo1Fswa0K"
        "cqsF4xYfihzFcnzCTmTCoc/Pex7HE2PY4hXBy0R5F63OZUfUfTRImr2v+NV6AxUQ0is="),
    "busted": ((86, 25, 234, 68),
        "eNrF0kEKgzAQheERFy7nCB6lV3PXZY7UK0XczCLN6+SFgk3oJgjKj5APlEyIyOCzxgaw3UCI644JUc2XJiiUnBTJaQZmUnby9wN4"
        "MieQ4BTYtbSTDpKVvhRFk2hL1lBZv8L7TGUg/v5EuSeMkfa09OQHyn2W3f4nH7tOww8P1DQhpEpATX+O8DrKynyAmpMtbEJm2Eav"
        "vXwAtzqgxw=="),
    "failed": ((96, 21, 224, 64),
        "eNq10sENwyAMBVDfemQERmE0soFHyCrZoCO0I3D07ffbroqUKoc0KrKEH7KMJRC5sor92zdYwwY1qXhWWIF1DKwm3DqMR2CEPZvG"
        "bx7iqPTdGG5NqzFYz6mi/sh19gv3nXHKmUyPb6/pTd7W9LKz2oEfdF6LT//r7hF0TzeMFi4+uL/kwuzsj3sB/Ndzww=="),
    "victory": ((78, 40, 240, 95),
        "eNql01FKxDAQBuDUiPFBzAUWcwVPYDySBxCS4gE80s6yD77pFQpeIOBLH0J+Z9J1bbtRBAMlyUfaDpMZpf49zlt43UK3BjvqEuIp"
        "5kCyikv0su9maBhvZKFXeFUXCzSj+hHtDPWEt8pFdae0uq+YTeI4QRxCiKZP4alMSBoE9Ej2fQy9oE0+WuyBJ2SHLNhVdHgDDIpH"
        "qVjs4GPAC4oFLHtFxwjsUNwLTBmP2BdDiG4Hkx8EFRz5PiuOx1HgmH9B38DgYwO3f0aoFjZOes4az/GI+4p8smjBoSIO3yQ8U3i1"
        "aYWgIFlidBULY8DgM+eN0Qq6IxpkRlMEM6MX1JCb1ZnRCjrOZu4wyHWnLKi3ZDIXgApUayDL1Z/xM9QiqeXRjadlvenS94FjrX/U"
        "t7qLBYJOCo6Dn3ZuWOA0+zmaMs1bmqHOB1z00eXhh9Row819o1k7anXwGjettn5UXzmajZqntMLUwk/CYCdW"),
    "defeat": ((90, 41, 233, 82),
        "eNql0r1NBDEQBWCfFuHQJQwl0IFboQwi7BMShJRAKTijDZ8ISCc7I6328cZnfEB6Dvbnm9XOk8fOXbLu/8MO81Gw2W1BOUuv+j+S"
        "eQv9ynVjYlV5GV/csdglPg2pJtUkn0Wly/jxjlLDlGumOMmumTy4UJzvon5zCXuUsLK1mghf4VEFOaGaJHxgY1VwwJDXA+WzRSjT"
        "heo1+Yo17lsUjVNiMfEq6kzgqwwJ9SRhSJgiJo/MOQWFAnU4Szap/pc4kyyfU7YuLj5PURN1aXQPymlQyhTRtLde5XajWOZYuQVS"
        "5NhA+SrhCGtMQQMzI3MWmeGkBKzpbYhtpRTPDYF6k9WGLmWBxuNJGg8Guztmfm+LCcfFGVQXXViaw8+B6OvqgjP6DQDDCMY="),
}
