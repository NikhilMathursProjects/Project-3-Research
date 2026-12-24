import inspect


class Parent:
    parent_class_var = "I am from Parent"

    def __init__(self, a):
        self.a = a


class Child(Parent):
    child_class_var = "I am from Child"

    def __init__(self, a, b=10):
        super().__init__(a)
        self.b = b


# 1. See the __init__ source code and signature
print("--- __init__ Signature ---")
print(inspect.signature(Child.__init__))

print("\n--- __init__ Source Code ---")
print(inspect.getsource(Child.__init__))

# 2. See variables defined directly on the Child class (class attributes)
print("--- Child's Own Class Variables ---")
child_vars = {k: v for k, v in vars(Child).items() if not k.startswith("__")}
print(child_vars)

# 3. See inherited class variables (walking the Method Resolution Order)
print("\n--- Inherited Class Variables ---")
inherited_vars = {}
for base in Child.__mro__[1:]:  # Skip Child itself (index 0) and object
    if base is not object:
        for k, v in vars(base).items():
            if not k.startswith("__") and not callable(v):
                inherited_vars[f"{base.__name__}.{k}"] = v
print(inherited_vars)

# 4. See instance variables (requires creating an instance)
instance = Child(a=5)
print("\n--- Instance Variables (Own + Inherited from __init__) ---")
print(vars(instance))
