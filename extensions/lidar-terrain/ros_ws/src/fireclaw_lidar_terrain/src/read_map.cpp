// Independent binary round trip for the replay acceptance test.
#include <octomap/OcTree.h>
#include <iostream>
#include <string>

int main(int argc, char** argv) {
  octomap::OcTree tree(0.01);
  const bool export_occupied = argc == 3 && std::string(argv[2]) == "--occupied";
  if ((argc != 2 && !export_occupied) || !tree.readBinary(argv[1])) return 1;
  size_t occupied = 0, free = 0;
  for (auto it = tree.begin_leafs(); it != tree.end_leafs(); ++it) {
    if (tree.isNodeOccupied(*it)) ++occupied;
    else ++free;
  }
  std::cout << tree.getResolution() << " " << tree.size() << " "
            << occupied << " " << free << std::endl;
  if (export_occupied) {
    for (auto it = tree.begin_leafs(); it != tree.end_leafs(); ++it) {
      if (tree.isNodeOccupied(*it))
        std::cout << it.getX() << " " << it.getY() << " " << it.getZ()
                  << " " << it.getSize() << '\n';
    }
  }
  return (occupied && free) ? 0 : 1;
}
