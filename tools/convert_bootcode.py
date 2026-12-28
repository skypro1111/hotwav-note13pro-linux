import sys
import xml.etree.ElementTree as etree

def write_bootcode(bootcode):
    instructions = [int(instruction, base=0) for instruction in bootcode.split(' ')]
    with open(sys.argv[2], 'wb') as f:
        for instruction in instructions:
            f.write(instruction.to_bytes(4, 'little'))

doc = etree.parse(sys.argv[1])
partitions = doc.find('partion_item')
if partitions is not None:
    for part in partitions.findall('*'):
        bootcode = part.get('bootcode')
        if bootcode is not None:
            write_bootcode(bootcode)
            sys.exit(0)

sys.stderr.write('Could not find bootcode in XML file')
sys.exit(1)
