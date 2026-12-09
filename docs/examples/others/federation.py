
# --8<-- [start:example_1]
from detectmatelibrary.common.core import CoreComponent
import struct


class NewComponent(CoreComponent):  # Inherit from CoreComponent
    def __init__(self, elems=(), name="FedExample", **kwargs):
        self.elems = list(elems)
        super().__init__(name=name, **kwargs)

    def aggregate_strategy(self, components):
        final_list = []
        for component in components:
            final_list.extend(component.elems)

        final_list = list(set(final_list))
        for component in components:
            component.elems = final_list.copy()

    def to_binary(self):
        return struct.pack(f">{len(self.elems)}h", *self.elems)

    def load_binary(self, binary):
        num_ints = len(binary) // 2
        self.elems = list(struct.unpack(f">{num_ints}h", binary))


# --8<-- [end:example_1]
# --8<-- [start:example_2]
component1 = NewComponent([1, 2, 3])
component2 = NewComponent([4, 5])
component3 = NewComponent([6])

component1 + component2 + component3

component2.aggregate()

print("Component 3", component3.elems)  # All components have been updated

# --8<-- [end:example_2]

# --8<-- [start:example_3]
component1 = NewComponent([1, 2, 3])
component2 = NewComponent([4, 5])
component3 = NewComponent([6])

component1 + component2 + component3

component2.aggregate()

print("Component 3", component3.elems)  # All components have been updated
# --8<-- [end:example_3]

# --8<-- [start:example_4]
component1 = NewComponent([1, 2, 3])
component2 = NewComponent([4, 5])
component3 = NewComponent([6])

component1.stack([component2, component3])

component2.aggregate()
print("Component 3", component3.elems)  # Component 2 aggregates only itself

component1.aggregate()
print("Component 3", component3.elems)  # Component 1 aggregates the stack

# --8<-- [end:example_4]

# --8<-- [start:example_5]
component1 = NewComponent([1, 2, 3])

binary2 = NewComponent([4, 5]).to_binary()
binary3 = (component3 := NewComponent([6])).to_binary()
print("Binary of Component 3", binary3)

component1.stack([binary2, binary3])
output = component1.aggregate(unstack=True)

print("Component 1", component1.elems)
print("Output binary", output)  # Output that we send to other components

# Apply the aggregated state to the remote component.
component3.load_binary(output)
print("Component 3", component3.elems)
# --8<-- [end:example_5]
