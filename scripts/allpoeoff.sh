#!/bin/bash

set -x

pi_ports=$(seq 1 48)

# Drop power on all the ports. No shutdown command first: the Pis' filesystems
# are overlays in RAM, so there is nothing to flush.
for p in ${pi_ports}
do
   poe.sh $p 2
done
